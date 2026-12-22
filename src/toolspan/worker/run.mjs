import { createInterface } from "node:readline";
import { newQuickJSAsyncWASMModule } from "quickjs-emscripten";

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const lines = input[Symbol.asyncIterator]();
const send = (message) => process.stdout.write(JSON.stringify(message) + "\n");

const module = await newQuickJSAsyncWASMModule();

const MAX_ERROR = 500;
const PRELUDE = `
const invokeTools = (calls) => {
  const reply = JSON.parse(__broker(JSON.stringify(calls)));
  if (!reply.ok) throw new Error(reply.error);
  return reply.results;
};
const invokeTool = (tool_id, args) => invokeTools([{ tool_id, arguments: args }])[0];
const __describe = (error) => {
  try {
    if (!(error instanceof Error)) return "Thrown value: " + String(error);
    return error.name + ": " + error.message + "\\n" + error.stack;
  } catch {
    return "The workflow threw an unreadable value.";
  }
};
(() => {
  let value;
  try {
    value = (function () {
"use strict";
`;
// The guest reports its own outcome: "R" plus JSON on success, or "E" plus an error.
const EPILOGUE = `
    })();
    if (value === undefined) {
      return "EThe workflow returned undefined. Add a top-level return.";
    }
    if (value !== null && typeof value === "object" && typeof value.then === "function") {
      return "EWorkflow code is synchronous. Remove async and await, and return a plain value.";
    }
    const json = JSON.stringify(value);
    return json === undefined ? "EThe workflow must return a JSON value." : "R" + json;
  } catch (error) {
    return "E" + __describe(error);
  }
})();
`;
const FIRST_LINE = PRELUDE.split("\n").length;

// Turn "Name: message\nstack" into one bounded line that points into the caller's code.
function explain(description, code) {
  const stackStart = description.search(/\n\s+at /);
  let message = stackStart < 0 ? description : description.slice(0, stackStart);
  message = message.trim().slice(0, MAX_ERROR);
  const lineCount = code.split("\n").length;
  const line = [...description.slice(Math.max(stackStart, 0)).matchAll(/workflow\.js:(\d+)/g)]
    .map((match) => Number(match[1]) - FIRST_LINE + 1)
    .find((number) => number >= 1 && number <= lineCount);
  if (line) message += ` (line ${line})`;
  if (message.startsWith("SyntaxError") && /\bawait\b/.test(code)) {
    message += ". Workflow code is synchronous. Remove async and await.";
  }
  return { kind: "error", message };
}

async function run(request) {
  const vm = module.newContext();
  try {
    const deadline = performance.now() + request.timeout_ms;
    vm.runtime.setMemoryLimit(8 * 1024 * 1024);
    vm.runtime.setMaxStackSize(256 * 1024);
    vm.runtime.setInterruptHandler(() => performance.now() >= deadline);
    const bridge = vm.newAsyncifiedFunction("broker", async (payload) => {
      send({ kind: "calls", payload: vm.getString(payload) });
      const response = await lines.next();
      return vm.newString(response.value);
    });
    try {
      vm.setProp(vm.global, "__broker", bridge);
    } finally {
      bridge.dispose();
    }
    const source = PRELUDE + request.code + EPILOGUE;
    const evaluation = await vm.evalCodeAsync(source, "workflow.js");
    if (evaluation.error) {
      // Syntax errors and exhausted limits land here. The guest catches the rest.
      const field = (name) => {
        try {
          return vm.getProp(evaluation.error, name).consume((h) => vm.getString(h));
        } catch {
          return "";
        }
      };
      try {
        return explain(`${field("name")}: ${field("message")}\n${field("stack")}`, request.code);
      } finally {
        evaluation.error.dispose();
      }
    } else {
      const result = evaluation.value;
      try {
        if (vm.typeof(result) !== "string") {
          return { kind: "error", message: "The workflow must return a JSON value." };
        }
        const outcome = vm.getString(result);
        const payload = outcome.slice(1);
        if (outcome[0] !== "R") return explain(payload, request.code);
        if (Buffer.byteLength(payload) > 65536) {
          return { kind: "error", message: "The workflow result exceeds 64 KiB. Return less data." };
        }
        return { kind: "result", payload };
      } finally {
        result.dispose();
      }
    }
  } finally {
    vm.dispose();
  }
}

try {
  for (;;) {
    const { value, done } = await lines.next();
    if (done) break;
    // Send the terminal response only after the guest has been disposed.
    send(await run(JSON.parse(value)));
  }
} catch {
  process.exitCode = 1;
} finally {
  input.close();
  process.stdin.destroy();
}
