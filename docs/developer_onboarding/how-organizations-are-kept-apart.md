# How organizations are kept apart

On the hosted service, each organization's work runs on machines of its own, with a data store of its own and an encryption key of its own.

```mermaid
graph TB
    subgraph acme [Organization A]
        A1[Agent seats]
        A2[Tool server seats]
        A3[Workspace seats]
        AV[(A's data store)]
    end
    subgraph beta [Organization B]
        B1[Agent seats]
        B2[Tool server seats]
        B3[Workspace seats]
        BV[(B's data store)]
    end
    GW{{Gateway: checks every connection}}
    PL[Motet platform: API, vault, records]
    A1 --> GW
    B1 --> GW
    GW --> AV
    GW --> BV
    PL --- GW
```

## A seat does one job for one organization

A **seat** is a small virtual machine. It runs one thing (an agent's turns, one tool server, one installed package, one workspace) for one organization. No seat serves two organizations.

A seat sleeps when its organization is quiet and wakes when work arrives. What it wakes from holds no identity and no secret; those arrive with the wake and are removed before it sleeps again.

## What a seat can reach

| A seat | Can reach | Cannot reach |
|---|---|---|
| Running an agent's turns | Its organization's data store through the gateway; the vault, for its own organization's key only; the internet | Any other organization's data or key; the database |
| Running a tool server | The stream it answers on; the internet | The vault; any organization's stored data |
| Running a workspace | The internet | The platform's data, its credentials, and every other seat |

No seat holds a database password, and no seat is handed a model provider key. An agent's seat reads its organization's own key at the moment of a model call. Code in a package you installed never receives it.

## A data store and a key of its own

An organization's working data lives in a data store that belongs to it alone. Its seats reach that store only through a gateway that checks each connection and sends an organization's requests to its own store and nowhere else.

Conversations, memory and files are encrypted under the organization's own key ([Isolation and encryption](./isolation-and-encryption.md#tenant-isolation-through-encryption)).

## The organization comes from the sign-in

Code that stores or reads data takes the organization from the signed-in person, never from an argument. There is no parameter through which a command could name another organization ([Isolation and encryption](./isolation-and-encryption.md#data-isolation-is-structural-not-a-convention)).

## The limits

- **Motet holds the keys.** That admins and staff cannot read your content is enforced by the product and its records, not by a key only you hold. An organization's key is replaced yearly and on request, by a person at Motet, and the keys it replaces are kept so older data still opens ([Isolation and encryption](./isolation-and-encryption.md#key-rotation)).
- **Many organizations share the physical servers.** The boundary between them is the virtual machine.
- **A stack you host yourself on Docker is different.** Its seats are containers, not virtual machines, and the gateway, the network rules and signed grants are at their defaults until you turn them on ([Run it yourself](./run-it-yourself.md#what-you-take-on)).

## Where to go next

- [Security and trust at Motet](./security-and-trust.md): the whole review on one page, with what is not protected
- [Isolation and encryption](./isolation-and-encryption.md#compute-isolation-seats): each of these rules in full
- [Your people's data](./your-peoples-data.md): what an organization's admins can read, and the record of it
