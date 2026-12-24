# Model keys

Every model call is paid for by someone's key with the provider. This page is where you decide whose: **Manage › Credentials › Model keys**.

![The Model keys page: one row per provider, showing whose key its calls use, your organization's own key, and whether Motet's key is allowed, with your organization's own model endpoints below](../images/manage-model-keys.png)

## What each column means

| Column | Meaning |
|---|---|
| **Calls use** | Whose key a call to this provider uses right now: your organization's, Motet's, or none |
| **Your key** | Your organization's own key with the provider, if you have set one |
| **Platform key** | Whether Motet's own key may be used for this provider when you have none |

Your organization's own key always wins. If the provider rejects it, the call fails and says so. It is never retried on Motet's key.

## Set your organization's key

**Set key** on the provider's row. The key is checked with one call to the provider and stored only if that passes.

```bash
motet providers set anthropic --from-env ANTHROPIC_API_KEY
motet providers test anthropic         # check the stored key again
motet providers list                   # whose key each provider's calls use
motet providers remove anthropic
```

The key is never shown again, to you or anyone: the page shows its last four characters, who set it and when.

## Who pays for a call

**Cost › Spend** has a **Who paid** card: what ran on your own keys, which your provider bills you for, and what ran on Motet's ([Spend and budgets](./spend-and-budgets.md)). Every model call records which it was.

The line above the table states the terms for calls on Motet's keys: any allowance and any markup.

## Your own model servers

Below the providers, **Model endpoints** adds a model server or gateway of your own, with its own sign-in ([Model endpoints](./model-endpoints.md)).

## Which models agents use

A key makes a provider usable; it does not choose a model. An agent's model is in its own settings, and **Manage › Agents › Models** lists the models your organization can reach ([Supported Models](./supported-models.md)).

## The limits

- **A key is for the whole organization.** There is no key per project or per person.
- **Whether Motet's key may be used is Motet's setting**, not one you change here.
- **Code in a package you install never receives a key.** It asks Motet to make the call.
