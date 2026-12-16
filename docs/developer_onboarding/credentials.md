# Credentials

Agents act on other systems, so Motet holds secrets: your organization's keys, and each person's own sign-ins. This page says where they live and who, or what, can use them. They are under **Manage › Credentials**.

```mermaid
graph TB
    subgraph org [Your organization's]
        K[Model keys]
        C[Credentials for tools and packages]
    end
    subgraph person [Each person's own]
        L[Their sign-ins to outside services]
    end
    K --> A[A model call]
    C --> B[A package that names it]
    L --> T[A tool acting for that person]
```

## Three kinds

| Kind | Whose | Used by | Managed on |
|---|---|---|---|
| **Model keys** | The organization's | Model calls | **Model keys** ([Model keys](./model-keys.md)) |
| **Credentials** | The organization's, or one project's: a key for a system your tools call | A package whose manifest names that credential, and nothing else | **Credentials** |
| **A person's sign-ins** | Each person's own: the accounts they connected and the tokens they saved | A tool acting for that person, in a conversation of theirs | Their own Lockbox in Chat Explorer; you see which services are connected on **Services** |

## What nobody can do

- **Read a person's sign-in or a model key back.** They are used, never shown: not to the person who stored them, not to an admin.
- **Use a person's sign-in for someone else.** An agent working for Ada reaches GitHub as Ada. It cannot use Grace's connection.
- **Hand a secret to an agent's model.** A tool uses the credential to make its call; the model sees the result, not the key.

## What an admin can do

- **Store and replace your organization's credentials**, and remove them. An admin can also read one of these back; each read is written to the Audit record.
- **See what is connected**: which services each person has connected and which need connecting again (**Services**, the People page, `motet people services`).
- **See what uses a credential**: a package's install confirmation names the credentials it may read ([Integrations and packages](./integrations-and-packages.md)).
- **See that it was used**: reads, stores and deletions are written to the Audit record.

A person whose connection has expired is asked to sign in again the next time an agent needs it.

## When someone leaves

Removing a person stops their sign-ins being used at once ([People and roles](./people-and-roles.md#remove-someone)). Your organization's own credentials are not theirs and are unaffected; replace any key they knew.

## The limits

- **Motet holds the keys that protect these secrets.** That nobody reads them is enforced by the product and its records, not by a key only you hold.

[The Lockbox](./lockbox.md) has the routes and commands for a person's entries and for the organization's own. [Credentials for an MCP server](./mcp-oauth-credentials.md) is for whoever publishes an integration.
