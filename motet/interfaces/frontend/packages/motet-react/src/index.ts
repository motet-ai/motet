/**
 * Motet React
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     React hooks over ``@motet/client`` with no UI library: a provider that
 *     holds how requests reach the API and the tree's turn runner, a chat
 *     hook for one conversation, a hook for what waits for the person's
 *     approval, a hook for their list of conversations, and the hooks Motet's own chat app uses to follow many
 *     live turns at once and to throttle a fast stream.
 *
 * Dependencies:
 *     - react 18 or newer
 *     - @motet/client: every call and all state; import its functions and
 *       types from there
 *
 * Usage:
 *     import { MotetProvider, useChat } from "@motet/react";
 *     import { bearerAccess } from "@motet/client";
 */

export { MotetProvider, useMotet } from "./MotetProvider.tsx";
export type { MotetContextValue, MotetProviderProps } from "./MotetProvider.tsx";
export { useChat } from "./useChat.ts";
export type { UseChatOptions, UseChatResult } from "./useChat.ts";
export { useApprovals } from "./useApprovals.ts";
export type { UseApprovalsOptions, UseApprovalsResult } from "./useApprovals.ts";
export { useConversations } from "./useConversations.ts";
export type { UseConversationsOptions, UseConversationsResult } from "./useConversations.ts";
export { useLiveTurns } from "./useLiveTurns.ts";
export { useThrottle } from "./useThrottle.ts";
