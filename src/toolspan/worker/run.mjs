import { writeSync } from "node:fs";
import { createInterface } from "node:readline";
import {
  newQuickJSAsyncWASMModuleFromVariant,
  newVariant,
  RELEASE_ASYNC,
} from "quickjs-emscripten";

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const lines = input[Symbol.asyncIterator]();
const send = (message) => process.stdout.write(JSON.stringify(message) + "\n");

// QuickJS's own memory limit stops one large allocation but does not add up small ones in this
// build. The WASM memory maximum bounds the total. The module's first 16 MiB is its baseline.
const HEAP_BYTES = Number(process.argv[2]);
const BASE_PAGES = 256;
const wasmMemory = new WebAssembly.Memory({
  initial: BASE_PAGES,
  maximum: BASE_PAGES + Math.ceil(HEAP_BYTES / 65536),
});
const module = await newQuickJSAsyncWASMModuleFromVariant(
  newVariant(RELEASE_ASYNC, { wasmMemory }),
);

// The library does not check for failed allocations and would write through a null pointer,
// corrupting the module. End the worker with a clear error instead.
const wasm = module.getFFI().module;
const malloc = wasm._malloc;
wasm._malloc = (size) => {
  const pointer = malloc(size);
  if (!pointer) {
    const message = "The guest heap is full. Request less data or keep less of it.";
    writeSync(1, JSON.stringify({ kind: "error", message }) + "\n");
    process.exit(1);
  }
  return pointer;
};
// Suspending the guest during a call needs its own unchecked allocation of about 80 KiB.
const SUSPEND_RESERVE = 256 * 1024;

const MAX_ERROR = 500;
const PRELUDE = `
const invokeTools = (calls) => {
  const reply = JSON.parse(__broker(JSON.stringify(calls)));
  if (!reply.ok) throw new Error(reply.error);
  for (const result of reply.results) {
    // Not enumerable, so returning a whole reply does not repeat its output.
    Object.defineProperty(result, "data", { configurable: true, get: () => __data(result) });
  }
  return reply.results;
};
const __data = (reply) => {
  if (!reply.ok) throw new Error(reply.error);
  let value = reply.result.structuredContent;
  if (value === undefined) {
    value = (reply.result.content || [])
      .filter((item) => item.type === "text").map((item) => item.text).join("\\n");
    try { value = JSON.parse(value); } catch {}
  }
  Object.defineProperty(reply, "data", { value, writable: true });
  return value;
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
    let deadline = performance.now() + request.timeout_ms;
    vm.runtime.setMemoryLimit(HEAP_BYTES);
    vm.runtime.setMaxStackSize(256 * 1024);
    vm.runtime.setInterruptHandler(() => performance.now() >= deadline);
    const bridge = vm.newAsyncifiedFunction("broker", async (payload) => {
      wasm._free(wasm._malloc(SUSPEND_RESERVE));
      send({ kind: "calls", payload: vm.getString(payload) });
      const asked = performance.now();
      const response = await lines.next();
      // The host times tool calls and pauses its own clock while a person decides.
      deadline += performance.now() - asked;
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
        if (Buffer.byteLength(payload) > request.result_bytes) {
          const limit = request.result_limit;
          return { kind: "error", message: `The workflow result exceeds ${limit}. Return less data.` };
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
