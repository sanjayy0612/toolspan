import { createInterface } from "node:readline";
import { newQuickJSAsyncWASMModule } from "quickjs-emscripten";

const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
const lines = input[Symbol.asyncIterator]();
const send = (message) => process.stdout.write(JSON.stringify(message) + "\n");

const module = await newQuickJSAsyncWASMModule();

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
    const source = `
      const invokeTools = (calls) => {
        const reply = JSON.parse(__broker(JSON.stringify(calls)));
        if (!reply.ok) throw new Error(reply.error);
        return reply.results;
      };
      const invokeTool = (tool_id, args) => invokeTools([{ tool_id, arguments: args }])[0];
      JSON.stringify((function () {
        "use strict";
        ${request.code}
      })());
    `;
    const evaluation = await vm.evalCodeAsync(source, "workflow.js");
    if (evaluation.error) {
      evaluation.error.dispose();
      return { kind: "error" };
    } else {
      const result = evaluation.value;
      try {
        if (vm.typeof(result) !== "string") {
          return { kind: "error" };
        } else {
          const payload = vm.getString(result);
          return Buffer.byteLength(payload) <= 65536 ? { kind: "result", payload } : { kind: "error" };
        }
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
