declare module "node:test" {
  type TestBody = () => void | Promise<void>;
  export function test(name: string, body: TestBody): void;
  const defaultTest: typeof test;
  export default defaultTest;
}

declare module "node:assert/strict" {
  interface AssertStrict {
    equal(actual: unknown, expected: unknown, message?: string): void;
    strictEqual(actual: unknown, expected: unknown, message?: string): void;
    notEqual(actual: unknown, expected: unknown, message?: string): void;
    deepEqual(actual: unknown, expected: unknown, message?: string): void;
    notDeepEqual(actual: unknown, expected: unknown, message?: string): void;
    ok(value: unknown, message?: string): asserts value;
    throws(fn: () => unknown, error?: unknown, message?: string): void;
  }
  const assert: AssertStrict;
  export default assert;
}
