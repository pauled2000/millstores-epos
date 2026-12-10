# Millstores EPOS cash sales

For the legacy feature comparison and prioritised development checklist, see
[EPOS migration TODO](EPOS_MIGRATION_TODO.md).

A separate PySide6 app. Scan or enter barcodes into a basket; the
local store API calculates each line, applicable promotions and the total using
current catalogue prices, including selected PIC/Coach Party discounts.
It can record manually handled cash sales and create receipts. It does **not**
process card payments, refunds, arbitrary manual discounts or replace the
existing till. Payment-terminal integration is not implemented yet; validate
this stage on the test server before live use. Background central
sales upload is implemented by the store app, not by EPOS; confirm that the
compatible store and central versions are deployed.

For products with a known minimum age, the cash confirmation displays the
required ages and the sale is rejected if the restriction changes after review.
Update the store before updating EPOS. Older tills cannot sell products with
known minimum ages against the updated store; restart them using the launcher.

## Touch till interface (0.4.0)

The app starts full-screen for a **1024 x 768** or **1920 x 1080**, **100%
display scaling** Windows 11 till with a touchscreen and an Enter-terminated
barcode scanner. On larger displays the extra space is used for content rather
than scaling up the controls. Screens use the legacy Qt design's Century Gothic
text, rounded bordered headers and panels, and 72-pixel main action buttons.
The keypad is shorter to keep the till and recovery messages within 1024 x 768.
Action colours follow the existing till scheme:
red for exit/void, yellow for print/close, green for sale/accept, and blue for
navigation. The selling
screen uses the reference till's two columns of four changing action buttons.
**MANAGER** is disabled until server-backed staff permissions exist.
On entering **Till**, select **SALE** to start a basket, or **VOID** to return
to the menu. **REFUND** is shown but disabled: the store cannot yet record or
recover cash refunds safely. In a sale, **VOID** returns to the selection
screen after any basket is safely discarded.

### Staff badge login (0.4.2)

Deploy the updated store login API before updating EPOS. At startup scan an
active staff badge and press Enter (the scanner normally sends Enter). The
store checks the badge against its locally synced users; central need not be
online, but the store must be reachable and its catalogue initialised. A
separate setup command is used when the connection is missing or needs repair.
The red **Shutdown** button closes EPOS; it does not shut down Windows.
After login, the menu and till show only the signed-in user's first name.
Select **Till** to begin or **Stock** for a read-only catalogue search by
description, barcode or concession. Stock quantities are not available.
The product reference is shown when the store API provides it; the legacy
import date is not synced.
**Invoices** searches, browses and reprints this till's completed cash-sale
receipts. **Totals** and **Grand Totals** show and print today's cash figures,
including hourly amounts and per-till columns. The on-screen hourly summary
shows invoice counts and cash sales for each hour, alongside the per-till
figures. When opening hours are configured, it includes intersecting hours and
any hours with out-of-hours sales, marked `*`; otherwise it shows all 24 hours.
Menu enquiries fill the EPOS window and return to the menu on exit.
Totals and Grand Totals require a level-3 user.
Legacy invoices, card payments, refunds and other unavailable figures are not
included. The business day uses the store's configured timezone.
In **Receipts**, use
**Back to menu** to return without discarding the basket, or **Log out** to
return to the login screen. Logout is also available on the menu: complete,
void or hold an unfinished basket and resolve any pending recovery first.
Finish or clear a partially entered barcode before returning to the menu.
Recalled layaways remain protected by their existing recovery rules.
The screen also logs out after five minutes without input, unless a basket,
partial scan, operation or recovery is in progress. Read-only enquiry screens
close on idle logout once their current operation has finished.

Deploy and migrate the updated store before using the report screens. Older
stores still allow badge login, Till and Stock, but report buttons remain
disabled. The store binds a short-lived staff session to the till and enforces
the report permissions itself. Sessions refresh while signed in, including
while an unfinished basket blocks logout. If the store cannot refresh a
session, complete or recover the basket before logging in again. Synced user
removal or badge changes revoke sessions; level changes take effect on the next
report request. A newly promoted manager must log in again to enable the totals
buttons. Changing the store connection disables reports until the
original connection is restored or the operator logs in again.

This protection applies to the new report APIs, not every till operation:
sales and recovery APIs still authenticate the till, do not enforce user levels
and do not record the operator. Manager approval for other actions remains
unimplemented.

### PLU enquiry (0.4.1)

Deploy/restart the store with its PLU search API update before updating EPOS.
Select **PLU ENQ**, use
**ENTER TEXT** to search by description or barcode, optionally choose a
concession, and press **SEARCH**. A concession alone can also be searched.
Select a row and **ACCEPT** to add it using the current next-scan quantity.
Use **PREVIOUS** and **NEXT** for further pages; **EXIT** keeps the basket.
Results are read from the store's current catalogue, exclude internal barcodes
beginning `999` as in the original enquiry, and do not reserve prices.
Long result descriptions are shortened; the basket uses the store's full quote.
The concession picker in PLU and Stock Enquiry shows an alphabetical grid with
logos where configured, 20 per page. Deploy the updated store and central sync
before EPOS and allow a sync for logos to appear. Missing logos use a generic
icon; a warning identifies logos that could not be prepared.

The store checks that the selected product still matches its barcode when it
quotes the addition. Duplicate barcodes remain blocked, even if a concession
was selected; contact admin rather than choosing an ambiguous product.
Network/search/quote failures leave the existing basket and quantity unchanged.
PLU is unavailable while a sale or layaway needs recovery.

Use the on-screen numeric keypad for barcode entry. **QUANTITY** switches that
keypad to the next scan quantity; enter 1-999 and press **ENTER** to return to
barcode entry. It defaults to one and resets to one after a successful add;
a failed add keeps the entered quantity for retry. **BAG +1** always adds one bag,
independently of the next scan quantity. Selected-item manager edits are deferred.

**PAYMENT** changes the action buttons to the payment choices. Only **CASH** is
available; **REJECT** returns to Sale without losing the basket or discounts.
The cash dialog has its own keypad; **ENTER** adds a cash entry, never completes
the sale. Cash and quantity fields accept editing from their on-screen keypads,
not scanned goods/badges or clipboard paste. Scan rejection is shown explicitly.

There is no scan queue. Wait for each price request to finish before scanning
again. A scan during pricing, payment selection or unresolved recovery is rejected
visibly and must be scanned again. A rejected scan is consumed through its final
Enter even if the request finishes partway through it. Normal scanning focus is
retained when tapping basket rows or action buttons.

**VOID** asks before discarding an ordinary basket and then returns to the
SALE/REFUND selection. For a recalled layaway it asks for server cancellation
instead. **Receipts** contains receipt, layaway and recovery actions, plus
**Exit EPOS**; scroll that panel to reach the remaining buttons. The layaway
list also has a numeric search keypad.

The compact basket shows description, quantity, price, line total and age-check
status. **Selected item details** exposes barcode, concession and till-discount
details. Promotions and long status/error messages can be scrolled. A recorded
sale shows a prominent change-due banner, including if receipt printing fails.
No store API changes or new database migration are required for this interface.
Card payments, refunds and credit notes remain deferred pending business decisions.

## Setup on Windows

Install Python 3.10 or later, then in PowerShell in this folder:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m millstores_epos.app
```

For a movable development window, start it with:

```powershell
.\.venv\Scripts\python.exe -m millstores_epos.app --windowed
```

Without `--windowed`, EPOS remains full-screen for tills.

Use the store server's HTTPS origin, for example `https://store.example`.
The running EPOS version is shown in the window title and selling-screen header.
Version 0.4.2 adds badge login to the touch till interface above. After updating
the app files, close EPOS, run `.\.venv\Scripts\python.exe -m pip install -e .`
and restart it; an already running app continues using its previously loaded code.
Provision an individual till credential on the store server using its
`provision_till` management command. Close EPOS and run the following command
as the **same Windows user** that runs EPOS, including to repair a disconnected
or new till:

```powershell
.\.venv\Scripts\python.exe -m millstores_epos.app --setup
```

Enter the HTTPS address and credential and select **Save**. The credential
field is masked and the on-screen keyboard is available. The details are saved
together in Windows Credential Manager for the current Windows user on this
computer, and loaded next time that user starts the app. Saving checks the
address and credential format but does not test the connection.

To replace them, run the setup command again and save the new details. Restore
the original connection if a sale or layaway needs recovery. This command hides
setup from normal screens; it is not an authentication mechanism. Other
programs running as the same Windows user can access that user's credentials;
protect the Windows account and restrict access to commands and till setup.
Treat the token like a
password and do not commit, email or log it. Credential Manager storage does
not persist the separate `REQUESTS_CA_BUNDLE` certificate setting.

The server certificate must be valid for the hostname and trusted by the
Python Requests certificate bundle. If using a private CA, set
`REQUESTS_CA_BUNDLE` to the CA certificate file before starting the app. Do not
disable certificate verification. The store app's preliminary till API must
be deployed behind a correctly configured HTTPS proxy; its default local
development HTTP server cannot satisfy this requirement.

Scan a barcode (a keyboard-style scanner can send Enter), or enter it and press
**Add**. Scan again to increase the quantity; select a row and use **Remove one
selected** in **Receipts** to remove one unit. **Refresh prices** requests
a fresh quote for the entire basket; **VOID** discards an ordinary basket after
confirmation. For a recalled layaway, it confirms durable server cancellation
before clearing.

**Review checkout** requests another full quote from the store using the current
basket and selected till discount. If the final total has increased or decreased
since the displayed quote, a dialog shows the previous and updated totals and
asks for confirmation; Cancel is the default. Cancelling leaves the updated
prices visible but does not confirm checkout. Reviewing again still requires
confirmation of the rejected change. If the total is unchanged, the
fresh quote is reviewed without a dialog. A failed request never confirms
checkout, and an empty basket cannot be reviewed.

Changing the basket, discount or connection, refreshing prices, or clearing the
basket invalidates the previous review. Each subsequent **Review checkout**
requests fresh prices again. Review alone does not reserve prices, authorise
restricted items or record a sale.

**NHS/PIC** and **Coach Party** are mutually exclusive toggle buttons. They use
the concession rates configured in central admin (`pic_discount` and
`group_discount`), not a fixed 10%. Click the active button again to remove it.
The selection remains while adding/removing items or refreshing prices, and
clearing the basket removes it. A failed request keeps the last accepted
selection and quote. The store chooses the best combination of promotions and
the selected discount; an item used by a promotion cannot also get PIC/Coach
Party. Selected item details show its till-discounted quantity, percentage and saving.
No staff authorisation is implemented yet.

**BAG +1** adds barcode `5024842200850` using the store's current price;
click again to increase its quantity. It is a shortcut, not a manual-price
item: the barcode must exist in the store catalogue. Bags are excluded from
PIC/Coach Party discounts, as in the original POS.

Each successful add, removal or refresh re-prices the whole basket at the
store. The display shows the subtotal, promotion names and savings, and final
total; line totals are before promotions. Capped promotions are excluded.
If a request fails, the previous basket remains visible, marked as
possibly out of date. Prices can also change after a successful quote; a checkout
review does not lock prices. Unknown barcodes,
duplicate barcodes, inactive stores and network or certificate failures are
displayed rather than silently selecting a product. The store server must have
a successfully synchronised active catalogue and the promotion-aware basket API
update deployed. Upgrade the store and this app together.
Manual-price and unknown-barcode items are not supported in this step.

## Automatic updates on tills

`scripts\update-and-launch.ps1` is the recommended way to start EPOS on a till.
On each start it fetches release tags from GitHub, and if a newer `v*` tag than
the running checkout exists, checks it out, reinstalls with
`pip install -e .`, and then launches the app. If the till is offline or the
update fails, the current version launches unchanged; activity is logged to
`update.log` in the repository folder.

Till setup (once, after the Setup on Windows steps above):

1. Clone this repository with `git clone`, not a copied folder, so tags can be
   fetched.
2. Create a shortcut in the till user's Startup folder (`shell:startup`) with
   the target:

   ```text
   powershell.exe -ExecutionPolicy Bypass -File C:\Git\millstores-epos\scripts\update-and-launch.ps1
   ```

Releasing an update to every till is then: bump `__version__`, push a `v*` tag
(for example `v0.4.2`), and restart EPOS on the tills. Tills only move between
pushed release tags; they never run unreviewed branch tips. Use
`-NoUpdate` to launch without checking for updates. Respect the deployment
ordering notes above (deploy compatible central/store versions first) before
pushing a tag that tills will adopt.

## Cash payments, sales and receipts

**PAYMENT**, then **CASH**, always requests a fresh quote, even after a previous checkout
review, and confirms changed totals. For age-restricted items, the operator
must confirm the required age check before entering cash. Enter one or more
cash amounts in pounds and select **Add cash**. The dialog shows cash
entered, outstanding balance and estimated change; the store calculates and
checks the authoritative total, cash received and change.

Use **Record cash sale** only after receiving the entered cash. It is disabled
while cash is insufficient. Cancelling records nothing; return any cash received.
The sale is recorded on the store server before a receipt is sent to the printer.
If prices change while cash is being entered, the server rejects the sale rather
than silently using another total: return the cash, discard the rejected attempt,
and start again. Zero-total baskets can be recorded without cash entries.

Each submission has a unique recovery ID. Before sending it, EPOS durably saves
the request in a local SQLite database under
`~\.millstores-epos\sales-recovery.sqlite3` for this Windows user. This contains
the basket, cash entries, store address and public till key ID, **not** the till
credential. It also caches the last completed receipt. Protect this directory
with the Windows account and do not delete it while a sale needs recovery.

After a timeout, connection failure or restart, an unresolved sale blocks basket
changes and new cash sales. Restore its original store address and till credential
and use **Recover cash sale**. This retries the same request ID and amounts; the
server returns the original result without recording another sale. Do not take
cash again. An unknown request cannot be discarded. **Discard rejected sale**
is available only when the server explicitly confirms rejection, and asks you
to confirm that any received cash has been returned.

The Windows default printer must be the ESC/POS-compatible thermal receipt
printer used by the original POS (80 mm paper, 48 columns in the default font).
Deploy the central 48-column validator first, then the store receipt update,
then EPOS 0.2.4 or later. New receipts use 48 columns; older 42-column receipt
text is preserved for reprints. Printing sends a
RAW spool job, selects CP437 for pound signs, feeds the paper with three extra
blank lines before cutting, and pulses
the printer's cash-drawer port 0 for a new sale with cash. No drawer pulse is sent
for reprints or zero-cash sales. Printer failures do not undo sales. Use **View
last receipt** or **Reprint last receipt** rather than recording the sale again.
Unsupported printer characters are replaced with `?` and a visible warning;
the on-screen/server receipt retains the original text.

The store logo configured in central admin is printed centred above the receipt
text and shown in **View last receipt**. The store saves a black-and-white logo
snapshot with each new sale; reprints use that saved image, even without a network
connection or after the central logo changes. The image keeps its proportions
within 576 x 256 dots (approximately 72 x 32 mm at 203 dpi), on a white background.
The printer must support ESC/POS `GS v 0` raster graphics as well as text.
The receipt preview uses a fixed 80 mm paper layout with a 72 mm printable area,
black text and a white background, independently of the app's light/dark theme.
The saved logo is scaled from its printer-dot width into that same printable
area; the 48-column text block is centred within it. Resizing the window does not widen
the paper, and longer receipts scroll as a whole using either the mouse wheel
or scrollbar; text remains selectable for copying. The screen size uses Qt's
logical DPI; it is a proportionate preview, not a guarantee of physical size on
every monitor. This display styling does not change printer data.
Install the updated store dependencies and restart the store before updating EPOS.
Older receipts and stores without a logo continue to print text only. If a logo
cannot be prepared, the sale and text receipt still work and a visible warning
asks the operator to contact admin. No database migration is required.

Receipts include the store address, receipt number, store-local date/time, till,
products and concessions, promotions/till discounts, total, cash entries and
change. These are ordinary sales receipts, not VAT invoices. Product and store
details are frozen with the sale; later catalogue sync cannot rewrite receipts.
The store admin exposes completed sales read-only and its worker uploads them
to a compatible central deployment. Sales-history search at the till, refunds
and card-terminal integration remain future work.

## Layaways (suspended transactions)

EPOS **0.3.0** adds **Hold transaction** and **Layaways / Recall**. Deploy the
store layaway migration/API first, then update/restart EPOS. No central update
is required. This is a temporary suspension **before payment**, not a deposit,
reservation of stock, credit agreement or completed sale. Refund processing
remains unimplemented; currently supported sale baskets can be suspended.

1. Select **Hold transaction**. The store durably saves the goods, quantities,
   selected PIC/Coach Party mode and a priced snapshot, then issues a number
   such as `H5-00000001`. The till clears only after both the server acknowledgement
   and local recovery data are saved.
2. A 48-column goods slip prints with the number, estimated total and
   **LAYAWAY - NOT A SALE**. No payment, sale upload or drawer pulse occurs.
   **View last layaway** / **Reprint last layaway** use the saved slip/logo,
   including offline. A printer failure does not lose or duplicate the hold.
3. With an empty basket, select **Layaways / Recall** on **any till in the same
   store**. Find the printed number (or just its numeric sequence), select it
   and **Recall**. Lists are paginated, 50 at a time. The store exclusively claims
   the layaway for that till and rechecks current prices/promotions. Price and
   promotion changes are shown; the saved slip is not rewritten. If a product
   is no longer available, recall fails explicitly and the hold remains saved.
4. Serve the restored basket normally. A visible number identifies the recalled
   transaction. Its claim and subsequent basket edits survive restart on this
   till. Restore its original store address/individual till credential if needed.
   The eventual cash sale closes the layaway atomically; it is that completed
   sale, not the suspended transaction, which uploads to central.
5. If the customer does not return, select the held transaction in **Layaways /
   Recall**, then **Cancel layaway**. A recalled basket must be cancelled on its
   owning till using **Cancel recalled layaway**. Another till cannot cancel or
   recall it while it is in use. Cancellation is retained in the store's
   read-only layaway admin; it records no sale/refund. Holding an edited recalled
   basket again cancels the old hold and prints a **new number**.

Layaway action IDs, unresolved actions, the current recalled basket and the last
slip are saved in the same local recovery database as cash sales, without the
till credential. After a timeout/restart, **Recover layaway** retries the
**original action ID**, preventing duplicate holds/recalls. An unknown outcome
blocks basket changes, new holds/recalls and payments; never repeat it with a
new ID or delete the recovery database. **Discard rejected action** is available
only after an explicit matching server rejection and retains the basket.
Pending cash-sale recovery remains separate and must be resolved before any
layaway operation. Do not run multiple EPOS instances for the same till/Windows
user; conflicting local recovery updates are rejected rather than overwritten.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The GUI tests use Qt's offscreen platform. Cash-sale API and printer tests use
test data and mocked network/printer calls; they never send output to a printer.
