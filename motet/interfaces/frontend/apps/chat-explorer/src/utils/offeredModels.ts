/**
 * Motet - Chat Explorer - Offered Models
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Which of the models the API lists the composer's model select offers.
 *     Run: npx tsx --test src/utils/offeredModels.test.ts
 */

type ListedModel = {
  provider: string;
  available?: boolean;
};

/** A model is offered unless the API says a call could not be served, or it is the mock test model. */
export function isOfferedModel(model: ListedModel): boolean {
  if (String(model.provider || "").trim() === "mock") return false;
  return model.available !== false;
}
