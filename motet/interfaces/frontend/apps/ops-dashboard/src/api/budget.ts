/**
 * Motet - Ops Dashboard - Budget API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     The signed-in organization's budget (GET and PUT /api/v1/cost/budget)
 *     for Cost › Budgets. The form and the request body are in
 *     ``budgetRules.ts``. A refusal raises the API's error.
 *
 * Usage:
 *     const limits = await fetchBudget();
 *     await saveBudget(form);
 */
import { getAuthHeaders, readHttpError } from "./http";
import { budgetUpdate, type BudgetConfig, type BudgetForm } from "./budgetRules";

const BUDGET = "/api/v1/cost/budget";

export async function fetchBudget(): Promise<BudgetConfig> {
  const response = await fetch(BUDGET, { headers: getAuthHeaders() });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}

export async function saveBudget(form: BudgetForm): Promise<BudgetConfig> {
  const response = await fetch(BUDGET, {
    method: "PUT",
    headers: { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify(budgetUpdate(form)),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}
