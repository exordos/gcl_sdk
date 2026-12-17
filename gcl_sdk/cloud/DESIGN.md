# Multicloud provider clients

## Reconciliation cost

These requirements apply to every provider driver and its callers in Core
and the SDK. They define the target behavior for reconciliation.

During a full inventory pass, read each required collection once per provider
connection and scope, following pagination. Index the results by resource ID
and ownership marker. Keep the indexes local to the pass and invalidate or
update affected entries after writes. Preserve ownership and duplicate checks.

-   Reuse the network's port list and subnet data when checking individual ports.
-   Reconcile each shared security group and its rules once per scope.
-   Join volumes and ports to servers using the inventory. Avoid a separate
    server lookup per attachment or a port listing per VM.

For unchanged state, issue no writes. With fixed scopes and page counts,
the number of API calls must stay constant as more resources share the same
dependencies. Process inventory in linear time in the number of objects and
relationships. If a provider requires a detail request for data absent from
bulk responses, document the exception and fetch each distinct object at
most once per pass.

## Polling

Process changes to desired state promptly. Poll pending operations at a short
interval and run full drift checks less frequently for stable resources.
Use bounded exponential backoff with jitter on transient failures and respect
provider retry delays. A failed or incomplete listing must never be treated
as evidence that a resource is absent.

## Regression tests

Count provider calls and returned objects for an unchanged pass with a fake
provider. Compare 1, 10 and 100 resources with pagination disabled.

-   Use one network, one subnet and one security group shared by all ports.
    Assert one port listing and one read of the group's rules per pass.
-   Use one pool with one attached volume per VM. Assert that increasing the
    VM count adds no per-attachment server reads or per-VM port listings.

Assert zero writes in both cases. Repeat with pagination enabled and verify
that additional reads correspond only to additional pages.
