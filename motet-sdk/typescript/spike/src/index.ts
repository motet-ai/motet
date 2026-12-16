// Motet TypeScript SDK spike - the package surface a bundle imports.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// `import { command, tool, z } from "@motet/sdk"`. Zod is re-exported so a
// bundle and the host validate with one copy of it.

export { z } from "zod";
export { command, tool, type Handle } from "./registry.ts";
export { MotetContext, Observation, type StateScope } from "./context.ts";
export {
  BundlePermissionRefused, CallCancelled, CallSuspended, CommandExecutionError, HelperError, ProcessGone, RemoteError,
  isControlError,
} from "./errors.ts";
