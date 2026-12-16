// Motet TypeScript SDK - what a bundle imports as @motet/sdk.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.

export { z } from "zod";
export * from "./errors.ts";
export {
  MotetContext, Observation, type CallContext, type CommandTarget, type LockboxEntry,
} from "./context.ts";
export {
  command, handler, tool, type CommandSpec, type EventBatch, type Handle, type HandlerSpec, type ToolSpec,
} from "./registry.ts";
export { ERROR_CODES, INTERFACE, METHODS, type ErrorName, type MethodName, type MethodTypes } from "./interface.ts";
export { FrameError } from "./wire.ts";
