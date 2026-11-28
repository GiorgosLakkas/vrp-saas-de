# Sprint 16C — Mobile route manifests

The /driver browser page now supports date filtering, assigned route selection,
and an ordered, read-only manifest obtained from the existing driver-scoped
route endpoint. The list endpoint accepts an optional ISO delivery_date query
alongside limit/offset. No new database migration, solver change or paid service.

## Driver workflow

Sign in with the issued driver credential, select a released assignment,
optionally filter by civil delivery date, then open the route. See vehicle,
planned distance/duration/demand, depot departure and return, stop IDs in
the approved order, coordinates, planned arrival/service/departure times,
service windows, demand, service duration and modeled breaks. Route-level
Google Maps legs and individual stop/depot destination links are explicit
user actions; no embedded external map requests, location collection,
tracking or automatic navigation. Navigation links may choose different
roads; they do not change the stored sequence. The existing order schema
does not store customer names/street addresses; use IDs and coordinates,
not invented addresses. Demand units are not assumed to be weight.

Clock times are arithmetic from the released HH:MM planning start with
day offsets for overnight work, not converted using the phone timezone.
These are planned civil clock labels, not DST-resolved timestamps or live
ETAs. Actual breaks and driving/working-time rules remain the operator's
responsibility. Execution reporting is introduced separately in [Sprint 16D](SPRINT16D.md).

## Safety / refresh

No offline persistence, service worker or local storage of private data
(language preference only). Authenticated detail fetched on every open and
explicit refresh. Manifest is hidden during validation and removed on
failed requests, loss of network or when leaving/hiding the page. Returning
to the foreground loads the assignment list again; driver must reopen the
manifest. Cancellation and revocation apply on subsequent server requests;
no claim of instantaneous push or recall of viewed data. Manual refresh
before beginning work is required. Requests timeout after 15 seconds and
generation guards prevent late responses after page interruption.
Navigation URLs restricted to HTTPS www.google.com/maps/dir/ and generated
coordinate destinations; no external links automatically loaded.

Logout clears private data immediately but does not show the sign-in form
until the server confirms success. If logout fails or is interrupted,
the UI explicitly reports that sign-out was not confirmed and permits a
retry without automatically reloading private route data. This state is
in-memory only: a reload or new tab may still use an unrevoked session,
so confirm successful sign-out before leaving a shared device. The timeout
is bound to its own request controller, not a later request.

## Validation

API date filter and explicit field allowlist tested. Chromium HTTP and HTTPS
journey tests date filtering, mobile viewport, ordered manifest, translated
labels, link safety, cancellation refresh and clearing private DOM.
Both browser stacks also exercise a simulated failed logout, explicit
retry, successful logout response, cookie deletion and subsequent HTTP 401.
Node tests cover civil-clock overnight arithmetic, invalid inputs,
coordinate range and link validation. New CI required. Real phone,
real-road, accessibility and customer pilot acceptance still outstanding.

Next Sprint 16D: durable execution events, status updates and dispatcher
monitoring. 16E: integrated acceptance and recovery. No GPS, live ETAs,
offline event queue or proof of delivery.
