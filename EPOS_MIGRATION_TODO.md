# EPOS migration review and TODO

Reviewed: 24 November 2026.

Goal: give the new EPOS the familiar appearance and useful workflows of the
old till, while keeping the store API authoritative for pricing and transactions.
The old application is reference-only, not a codebase to modify or run.

This is a source/documentation review, not live hardware testing or confirmation
that these versions are deployed. The central application was not reviewed.
Central changes below are coordination requirements to investigate.

## Confirmed first milestone

- On 1 December, PLU enquiry was selected as the next workflow. Staff login
  remains deferred until the employee records are added to central admin.
- Reference: `bc_epos_prog_v2.py`, keeping the changing action-button layout.
- Hardware: Windows 11 Pro 64-bit, 1024 x 768 at 100% display scaling.
- Touch-only operation: no physical keyboard or mouse.
- The scanner sends Enter and is also used for employee/manager badges.
- Quantity defaults to one, can be set before scanning, and selected-item
  amendments belong to the later manager workflow.
- No scan queue: finish pricing before the next scan; reject premature scans
  visibly and require rescanning.
- Target card provider: Worldpay. Card payments, refunds and credit notes are
  explicitly deferred until the outstanding business decisions are made.
- Preserve as much useful old functionality as possible, except where there
  is an agreed better approach or a good reason not to carry it forward.

### Implemented in EPOS 0.4.0

The first touch-interface slice now includes the full-screen till shell,
legacy-position action grid, Sale/Payment button changes, numeric barcode and
next-quantity entry, touch cash entry, confirmed basket void, item count and
change-due banner. Receipt/layaway/recovery/setup actions remain available in
a scrollable tools tab. Setup has a masked credential text keyboard; layaway
search has a numeric keypad. Existing APIs and recovery formats are unchanged.

Premature scans are consumed through Enter, even when pricing finishes partway
through the rejected scan. Cash and next-quantity fields are keypad-only so
scanned products/badges cannot become money or quantities. Basket-row selection
and selling action buttons retain barcode focus.

MANAGER/PLU and unsupported tender choices are visibly disabled. There is no
simulated login or manager approval. The old app and store app were not modified.
Existing remove-one behaviour remains available; real staff permissions and
selected-item manager amendments are still to be implemented.

Validation: 67 EPOS tests pass, including seven focused touch/scan/layout tests.
The 1024 x 768 layout and touch dialogs were checked using installed Windows
fonts with Qt's offscreen platform. Actual till hardware, scanner timing, touch
drivers and deployed store/central acceptance remain outstanding, so T02 and
the end-to-end acceptance portions of T04-T07 are not marked complete.

### Implemented in EPOS 0.4.1

PLU enquiry searches description or barcode, optionally by concession, using
the updated authenticated store API. It supports touch input, paginated
concession/product lists and adding a selected result through a fresh quote.
The store checks the selected product ID when quoting; duplicate barcodes are
still rejected. The existing sale and recovery formats are unchanged.
Deploy/restart the store first; no schema migration or central update is needed.
T08 and T10 remain open for the separate catalogue/stock enquiry and end-to-end
acceptance. Staff login, card payments, refunds and credit notes remain deferred.

## Findings

### Keep the new foundation

The new EPOS already implements:

- Barcode scanning, repeated-scan quantities and removing one selected unit.
- Whole-basket server pricing, promotions, PIC/Coach Party and the bag shortcut.
- Fresh checkout quotes and confirmation when the displayed total changes.
- Cash entries, outstanding balance, change and age-check confirmation.
- Durable cash-sale requests and recovery after an unknown outcome.
- Server-created receipt snapshots, logo, preview, reprint and ESC/POS printing.
- Cash-drawer pulse for new cash sales, without pulsing on reprints.
- Hold/recall/cancel layaways, cross-till claims and restart recovery.
- Saved HTTPS connection credentials in Windows Credential Manager.

These should survive the interface redesign, not be replaced by legacy logic.

The store already supplies barcode lookup, quotes, cash-sale recording/recovery
and layaway APIs. It also has queued, retryable background sales upload to
central. The EPOS README has been corrected to distinguish that existing store
capability from the still-outstanding deployed store/central acceptance.
An EPOS-side upload mechanism is not needed.

### Main gaps

| Area | Legacy reference | Current gap / implication |
| --- | --- | --- |
| Appearance | 1024 x 768 central area, large coloured buttons, keypad, stacked screens, till/user header | Touch shell, badge login and menu are present; full workflow parity remains |
| Staff | Employee-card login, access levels, manager overrides, staff purchaser | Badge-verified screen login; till credential still authenticates the device, not the operator |
| Item entry | PLU/concession search, explicit quantity, manual-price/unknown items, price changes | PLU search and next-scan quantities are present; manual lines and manager changes need new contracts |
| Discounts | PIC/Coach plus manager-selected and staff workflows | PIC/Coach exist; staff/other authorised discounts do not |
| Payments | Cash, card, voucher, credit note and mixed entries | Store sale schema and EPOS are cash-only |
| Returns | Original receipt lookup and item selection | No refund API or returned-quantity tracking |
| Receipts | Invoice enquiry, historical reprint, gift receipt | Only last completed receipt available at the till |
| Reporting | Till totals, store-wide grand totals, hourly summaries and printing | No till reporting API/UI |
| Drawer | Authorised no-sale with a log/slip | Only sale-triggered drawer opening exists |
| Customer screen | Separate basket/total and change displays | No customer display |
| Stock screen | Catalogue search with price, reference and import date | No search UI/API; this is not evidence of stock-on-hand tracking |

The reference includes multiple payment variants: the main program has Worldpay
paths and the `bc_` variants include Barclays. Confirm the actual reference
entry point and target provider before integrating payments.

Exchange code exists, but the main reference disables its initial button.
Do not automatically treat every old code path as a required live feature.
Layaways are already present in the new application and need integration into
the familiar screen layout, not a fresh implementation.

## Architecture rules

1. EPOS talks to the local store over its authenticated HTTPS API, never directly
   to the legacy database or the new store PostgreSQL database.
2. The store validates prices, promotions, permissions and financial operations.
   GUI button restrictions alone are not authorisation.
3. EPOS owns scanner/touch interaction, printer/drawer/customer-display hardware
   and durable local recovery. The store owns financial records and audit.
4. Central owns catalogue/configuration and receives store transactions.
   New staff/configuration/financial formats may need coordinated central work.
5. Internet loss and store-LAN/server loss are different: the store's cached
   catalogue permits local trading without central internet access, but the
   current EPOS cannot price or complete sales without its store API.
6. Preserve immutable receipts and original request IDs. Unknown outcomes must
   be recovered, not cleared and submitted as new sales.
7. Match familiar UX, not legacy calculation quirks. The current pricing engine
   deliberately optimises overlapping offers; refunds must use original paid
   values rather than rerunning today's promotions.

## Prioritised checklist

Owners: **EPOS**, **Store**, **Central** (coordination), **Operations**.
IDs identify dependencies; work within a phase can be parallel where independent.

### Phase 0 - agree the reference and contracts

- [ ] **T01 - Confirm the operational baseline.** Operations.
  Identify the actual legacy entry point, screenshots of each used screen,
  till resolution/Windows scaling, scanner behaviour, printer/drawer model and
  payment provider. Mark features as required for launch, later, or retired.
  Done when there is an approved screen/feature checklist; do not copy inactive
  exchange or payment paths by assumption.
- [ ] **T02 - Confirm the test deployment and existing capability baseline.**
  EPOS + Store + Operations.
  Record compatible deployed versions/migrations; exercise quote, cash sale,
  recovery, receipt/logo/reprint, layaway cross-till recall and central upload.
  Verify internet-off trading while the local store remains reachable.
  Verify the corrected EPOS upload documentation against the deployed pair.
  Done when a test cash sale appears once locally and once centrally, including
  a lost-response retry, and existing flows have recorded acceptance results.
- [ ] **T03 - Agree API evolution and responsibility boundaries.**
  Store + EPOS + Central coordination. Depends on T01.
  Define contracts for staff sessions/permissions, catalogue search and status;
  outline manual lines, payments, refunds, history and reports. Decide how new
  schemas are versioned and how incompatible app/store versions are rejected.
  Preserve old receipt and recovery payload readability during upgrades.
  Done when each planned feature has an owner, request/response outline,
  failure behaviour and rollout order.

### Phase 1 - make the cash till familiar without changing financial behaviour

- [ ] **T04 - Build the familiar till shell.** EPOS. Depends on T01, T02.
  Recreate the header, large high-contrast rounded action buttons, basket,
  discounts, prominent total/items count and keypad in PySide6.
  Use the old 1024 x 768 content area as a reference, adapting to the actual
  supported screen/scaling rather than blindly fixing coordinates.
  Keep the current handlers and recovery guards; extract small UI components
  only where needed instead of rewriting transaction logic.
  Done when all essential cash controls fit the target touch screen without
  clipping and the existing cash/layaway tests still pass.
- [ ] **T05 - Separate sales from setup and navigation.** EPOS.
  Depends on T04.
  Move connection/printer configuration away from the selling screen; provide
  a menu/navigation structure for Till, Receipts, Totals and Catalogue.
  Keep unimplemented features clearly unavailable, not successful-looking
  placeholder actions. Keep unknown-sale/layaway recovery conspicuous.
  Do not call an unauthenticated setup screen "manager-only" before T09.
- [ ] **T06 - Add touch-friendly item and cash entry.** EPOS.
  Depends on T04.
  Add reusable numeric entry for barcode, quantity and cash, plus direct
  quantity editing and explicit item/transaction void confirmation.
  Keep barcode leading zeros, API quantity/basket limits, scanner focus and
  scan-again behaviour. Re-quote the complete basket after changes.
  Test scanning during busy/error states so input is not silently lost or
  applied to the wrong field; decide an explicit queue/rejection policy.
- [ ] **T07 - Integrate existing cash, discounts, receipts and layaways into
  the familiar workflow.** EPOS. Depends on T04, T05.
  Present Payment/Cash and a prominent change screen; expose Bag +1,
  NHS/PIC, Coach, Hold and Recall in predictable positions.
  Retain age checks, price-change confirmation, cancellation guidance,
  saved receipts and all unknown-outcome blocking.
  Done when a touch-only cash sale and held/recalled sale can be completed,
  recovered after restart and reprinted without duplicate sales/drawer pulses.

**First visible milestone:** T04-T07 give a recognisable cash-only test till.
This is not permission to replace the live till.

### Phase 2 - staff and catalogue workflows

- [ ] **T08 - Add catalogue/concession search APIs.** Store.
  Depends on T03.
  Provide paginated description/barcode/reference search and concession
  selection, with stable product IDs and relevant age/price fields.
  Decide whether duplicate barcodes remain a hard error or can be explicitly
  disambiguated; if supported, carry product identity consistently through
  quote, sale, receipt, layaway and recovery contracts.
  Do not work around ambiguity only in the GUI.
- [ ] **T09 - Implement staff login, sessions and permissions.**
  Store + EPOS + Central coordination. Depends on T03.
  Badge login now issues a store-enforced staff session for invoice and
  totals reports. Totals require level 3; synced user removal or badge changes
  revoke sessions. Sales and other existing operations still authenticate only
  the till and do not record the operator; broader permission work is required.
  The screen logs out after five minutes of inactivity when no transaction,
  partial scan, operation or recovery is in progress.
  Provide employee-card login, active/revoked staff handling, logout/lock,
  operator identity and action-specific manager approval.
  Decide the central source and store-local sync/revocation policy; avoid
  requiring central internet access on every login.
  Authorise restricted operations on the server and snapshot operator and
  approving manager where required.
  Test unauthorised direct API calls, revoked users, session expiry and pending
  recovery across logout/restart.
- [ ] **T10 - Build PLU and catalogue enquiry screens.** EPOS.
  Depends on T05, T08.
  PLU and read-only Stock enquiry are present using the same paginated search.
  Stock quantities and the legacy import date are not available.
  Add concession chooser, on-screen text keyboard, search results and Add to
  Basket; share search behaviour with a read-only catalogue enquiry screen.
  Show price/reference and clearly labelled available metadata.
  Do not label catalogue records as available physical stock.
- [ ] **T11 - Add authorised no-sale and audit events.** Store + EPOS.
  Depends on T09.
  Log operator/approver/reason and issue a drawer command/slip after acceptance.
  Design retry behaviour explicitly: a replay must not silently open the
  drawer again. Record hardware failure without inventing a sale.
  Extend audit to authorised void/override actions as their APIs are added.

### Phase 3 - manual items and additional discounts

- [ ] **T12 - Define and implement manual-price/concession lines and price
  overrides.** Store + EPOS + Central coordination.
  Depends on T03, T08, T09.
  Cover unknown barcode, concession-only sale and zero-priced catalogue item
  policies separately. Validate amounts/concessions and required approval.
  Use stable line IDs so differently priced instances of one barcode are not
  merged. Define promotion, age, commission/reporting and refund treatment.
  Extend quotes, sales, receipts, layaways, recovery and central upload
  together; never disguise a manual item as a catalogue-priced barcode.
- [ ] **T13 - Add staff purchases and approved additional discounts.**
  Store + EPOS + Central coordination. Depends on T09, T03.
  Establish configured rates/scopes and approval rules, record staff purchaser
  separately from the operator, and define interaction with promotions,
  PIC/Coach, bags, manual items and overrides.
  The store chooses/validates the result; the till must not invent percentages.
  Test rounding and no-double-discount cases.

### Phase 4 - non-cash payments and returns

- [ ] **T14 - Design and implement a multi-tender transaction model.**
  Store + EPOS + Central coordination. Depends on T03, T09.
  Replace the cash-only assumption with explicit tender entries and payment
  states while preserving old cash receipts and recovery data.
  Define quote/price commitment before taking irreversible card payments,
  partial payments, cancellations, change rules and reconciliation.
  A price change after card approval must have a defined recovery path.
- [ ] **T15 - Integrate the confirmed payment terminal/provider.** EPOS + Store.
  Depends on T01, T14.
  Implement sale/refund/status/cancel as supported by the provider, with
  durable transaction references and recovery for approval followed by
  network/process failure. A timeout is not proof of declined payment.
  Keep terminal calls off the GUI thread; retain only necessary permitted
  payment metadata. Validate with provider test tooling before live devices.
- [ ] **T16 - Add voucher and credit-note tenders.**
  Store + EPOS + Central coordination. Depends on T14.
  Define issuance, redemption, remaining balances, expiry and audit.
  Enforce concurrent redemption and replay protection server-side.
  Decide store-only versus cross-store usage; cross-store offline redemption
  cannot safely assume a current central balance.
- [ ] **T17 - Add receipt history and gift receipts.** Store + EPOS.
  Depends on T03, T05, T09.
  Provide permission-controlled, paginated receipt/date/till search and
  reprint of the saved receipt/logo, with a defined gift-receipt format.
  Decide how older legacy receipts are accessed after cutover: read-only
  import/archive or a separate authorised reference workflow, not direct
  database access from the new EPOS.
- [ ] **T18 - Add original-receipt-based refunds.**
  Store + EPOS + Central coordination.
  Depends on T09, T14, T17; card refunds also depend on T15.
  Select refundable original quantities, allocate original promotion/discount
  values and record links to the original sale. Prevent over-refund across
  tills and repeated requests; record refunds separately without rewriting
  sales. Define cash/card/credit-note destinations and no-receipt policy.
  Exchanges are a separate decision, not an automatic extension.

### Phase 5 - operational parity and release

- [ ] **T19 - Add till/store totals and reconciliation.** Store + EPOS.
  Depends on T09, T03.
  Start with supported cash sales: daily/per-till/store/hourly totals,
  transaction/item counts, discounts and cash received less change.
  Extend for refunds and other tenders as T14-T18 land.
  Use store business timezone and actual till identities, not a fixed number
  of tills. Decide whether close-of-day/cash-up is required beyond the old
  display/print reports; do not imply a reset/Z-report exists.
- [ ] **T20 - Add the optional customer display.** EPOS.
  Depends on T07.
  Mirror the accepted basket, discounts, total and change on a configured
  second monitor; handle absent/disconnected displays and never show
  credentials or manager/staff authentication prompts.
- [ ] **T21 - Add operator-visible status and deployment support.**
  Store + EPOS + Operations. Depends on T03, T05.
  Expose authenticated store/till identity, catalogue freshness and upload
  backlog/error status. Distinguish internet upload delay from store outage.
  Provide installation/update instructions, printer selection/test workflow,
  protected setup, compatible-version checks and recovery-preserving upgrades.
- [ ] **T22 - Complete staged acceptance and cutover.** All owners.
  Depends on the approved launch subset of T04-T21 and T02.
  Run existing mocked/offscreen suites plus focused tests for each new feature.
  Test real scanner/touch/printer/drawer/terminal hardware on test data.
  Cover concurrent tills, LAN/internet loss, restart after payment/hold,
  revoked credentials, price changes and printer failures.
  Reconcile a full test trading day locally and centrally; test store backup
  restore and till recovery retention. Agree launch blockers, training,
  historical receipt/credit-note handling and rollback before live use.

## Recommended implementation order

1. Agree T01-T03, including the exact old screen and provider baseline.
2. Deliver T04-T07 as the first cash-only visual/workflow milestone.
3. Build T08-T10 next: product search plus genuine staff permissions.
4. Bring forward T12 if manual/concession-priced sales are routine; otherwise
   tackle T14-T15 after staff permissions so card testing can start.
5. Complete required tenders, returns, reports and operational acceptance.

No realistic dates should be attached until the launch subset, manual-price
policy, staff source and payment-provider integration are confirmed.

## Evidence / starting points

- New GUI and workers: [app.py](millstores_epos/app.py).
- New API contracts/parsing: [api.py](millstores_epos/api.py).
- Durable sale state: [sales.py](millstores_epos/sales.py).
- Layaway state: [layaways.py](millstores_epos/layaways.py).
- Printer integration: [receipt_printer.py](millstores_epos/receipt_printer.py).
- Existing regression suite: [tests](tests).
- Store routes: [urls.py](../millstores-store/storeapp/urls.py).
- Store pricing/lookup: [till_api.py](../millstores-store/catalogue/till_api.py).
- Cash-only sale contract: [sales_api.py](../millstores-store/catalogue/sales_api.py).
- Current store models: [models.py](../millstores-store/catalogue/models.py).
- Existing upload: [sales_upload.py](../millstores-store/catalogue/sales_upload.py).
- Store deployment/limitations: [README](../millstores-store/README.md).
- Legacy screen layout: [epos_scr.ui](../ena_mill_epos/epos_scr.ui).
- Legacy workflow reference: [epos_prog.py](../ena_mill_epos/epos_prog.py)
  (login 1673, button states 1740-2826, payments 2827, PLU 4024,
  catalogue enquiry 4422, totals 4576/5100, receipt/refund selection 6627,
  manager approval 7012).
- Barclays variants: [bc_epos_prog.py](../ena_mill_epos/bc_epos_prog.py) and
  [bc_epos_prog_v2.py](../ena_mill_epos/bc_epos_prog_v2.py).
