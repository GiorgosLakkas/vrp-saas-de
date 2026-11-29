# Sprint 17F — Live operations integration and hardening

## Automated acceptance additions
- Existing HTTP/HTTPS browser smoke exercises a real dispatcher exception
  decision, reload of the decision, unchanged failed count, cancelled history,
  timing display, GPS default-off and absence of recovery controls once all
  stops are terminal.
- Positive recovery test invokes the actual optimization/scheduling pipeline
  with synthetic asymmetric matrices and mocked road geometry. Verifies
  distance, duration, departure/arrival offsets, one compute attempt and no
  changes to dispatch, progress or optimization history. This is not live OSRM
  evidence.
- Location API test exercises assignment revocation and cancellation fencing.
- Browser location TTL starts at request initiation (conservative); expired
  or hidden-view check-ins are discarded from the stored progress object as
  well as the DOM. Pure retention-policy test covers expiry and visibility.
  Network/browser runtime copies are not guaranteed erased.

## Gates before pilot
CI must pass; no production acceptance claim from adding tests. Manually
exercise a disposable deployment with real German OSRM coverage and a
real mobile device, including permission denial/withdrawal, offline and
revoked access, live refresh and time-window changes. Location remains
disabled unless a single pilot tenant is explicitly configured following
privacy/workplace review. No continuous tracking or background location.
No automatic route replacement, driver acknowledgement, actual retry
creation or customer-contact automation. Reoptimization remains a
single-vehicle confirmed-depot advisory. No legal compliance guarantee.
Do not enable the location feature in multiple API processes. Restore
and reconcile actual execution against operational records before resuming.

Sprint 17's planned first implementation ends here once CI passes.
Field validation and production gates remain open; extend controlled
replacement and driver acknowledgement separately before claiming fully
dynamic dispatch. No new schema, solver or paid service.
