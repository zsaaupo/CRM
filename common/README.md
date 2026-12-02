# Shared status models

`ProductStatus` is the renamed former `Status` model. It retains code, name,
description, is_active and the inherited TimeStampedModel audit fields. Product
references ProductStatus using the unique code.

`TradeStatus(TimeStampedModel)` has its own table, with code, name, description,
is_active and audit fields. Purchase and sales order status foreign keys reference
its unique code. Product and trade statuses are independent: the same code can
exist in both tables, and edits/deletes in one do not change the other.

Both are registered in Django admin as Product statuses and Trade statuses.
Their codes remain immutable through the existing status API/admin, and draft
cannot be deleted. Inventory status routes remain `/inventory/api/statuses/` and
`/inventory/statuses/`, with ProductStatus model permissions.

Migration 0002 renames the concrete model/table, preserves status IDs, codes,
audit fields and related products/orders, and creates the proxy metadata.
Purchase/sale follow-up migrations point their foreign keys to TradeStatus.
Existing common.*_status permissions become common.*_productstatus, preserving
grants and permission IDs where possible. Existing grants are also copied to
common.*_tradestatus for the proxy admin. Duplicate content types/permissions
are merged without dropping group/user grants. Rollback merges trade grants
back into the old Status permissions before removing proxy metadata.

Migration 0003 replaces the former TradeStatus proxy with an independent table.
It copies existing statuses, preserving IDs and audit timestamps, then repoints
the physical purchase/sales foreign keys. Existing content types, permission
grants and admin logs remain intact. All existing codes are initially copied for
compatibility; future product and trade changes are separate. Rollback copies
trade-only codes back to ProductStatus to preserve order references, keeping the
existing product labels where the datasets have diverged.

## Trade status settings

Settings → Trade status setting opens `/settings/trade-statuses/`. The list,
add (`/add/`) and edit (`/<id>/edit/`) pages reuse the product-status table,
fields and JavaScript controllers. Successful saves return to the list. Rows
have edit and delete actions when permitted; codes are locked after creation.

APIs under `/common/api/trade-statuses/` provide GET/POST, GET-only `list/`,
GET/PUT/PATCH/DELETE `<id>/` and PUT/PATCH `<id>/update/`. List responses have
20-row pagination and `q` searches name/code. Create responses contain `message`
and `trade_status`; updates return the record directly. Session authentication,
CSRF and common.view/add/change/delete_tradestatus permissions match the shared
API structure. Pages additionally require view permission to reach their list.

The default draft and trade statuses referenced by purchase or sales orders
cannot be deleted (409). Product references protect ProductStatus records only.
Settings edits apply exclusively to TradeStatus.

## ERP logo

Open **Settings → Logo** to check the current logo, upload a replacement, or
restore the built-in mark. The saved logo appears in the workspace, on sign-in
pages, and in branded PDF exports. PNG, JPEG and WebP uploads support files up to
5 MB and 4,096 pixels per side. The server stores a PNG copy scaled to at most
1,024 pixels per side and retains transparency.

The sidebar uses a display copy with empty transparent margins trimmed.

`GET /common/api/logo/` returns `is_custom`, `logo_url`, and `sidebar_logo_url`. Grant
`common.view_erpbranding` to open the page and read the settings. With
`common.change_erpbranding`, multipart `PATCH` accepts a `logo` file and `DELETE`
restores the default. Both writes use the session's CSRF token and record the
acting user in the audit log. The returned image URL is public so sign-in pages
can display the logo. Each upload gets a new URL to refresh cached images.

## POS payment gateways

For a local test on the normal CRM server, set `PAYMENT_SANDBOX_ENABLED=true`
and `PAYMENT_CALLBACK_ORIGIN=http://127.0.0.1:8000` in `.env`. Use your
regular CRM address and port for the callback origin. Django debug mode
allows the sandbox to use a loopback HTTP address. Restart Django after
updating its environment.

Sandbox payments create sales and post inventory and ledger changes to
the database used by this CRM. Completed online receipts show **Sandbox
sales receipt**. If the browser return is delayed, use **Verify payment**
to query SSLCommerz. For testing from another device or testing gateway
notifications, use an HTTPS origin reachable by that device and SSLCommerz.
Add the hostname to `ALLOWED_HOSTS`.

Keep the generated encryption key for the lifetime of the test database.
`PAYMENT_GATEWAY_KEYS` accepts comma-separated Fernet keys. Its first key
encrypts new credentials, and the remaining keys can decrypt existing
credentials and pending attempts.

1. Create a test cashier, warehouse, stocked product priced in BDT, and an
   active bank or mobile banking account to use as the gateway clearing account.
2. In **Settings → Payment scopes**, add the display name **POS** with code
   `pos`. In **Settings → Payment
   gateways**, assign SSLCommerz to POS, choose **Sandbox**, and select the
   clearing account. Set Store ID to `testbox` and Store Password to `qwerty`.
   These are the [provider's published demonstration values](https://developer.sslcommerz.com/doc/v4/index.html).
3. In POS, choose **Take payment → Online**, select **SSLCommerz (sandbox)**,
   then choose an available payment method. POS lists the methods returned by
   the merchant's SSLCommerz session. **All available methods** opens the
   provider's full selection. Use **Copy checkout link** to pay on another device.
   The provider publishes sandbox payment instruments in its integration guide.
4. Use **Verify payment** when a callback is delayed. In a deployed test environment,
   schedule `manage.py recheck_gateway_payments` periodically to recheck payments
   after missed callbacks.

Users with view and add payment scope permissions can create named scopes in
**Settings → Payment scopes** and assign them to a gateway. The scope list
shows the checkout connection for each code. POS uses `pos` and additional
scopes become available at checkout when their payment flow is integrated.

**Payment review** shows merchant and provider references, the gross amount
and the provider's net amount. Use these with the provider settlement statement
to reconcile the clearing account. Post the net payout as a fund transfer
from the clearing account to the bank account. Use the payout reference as
the transfer reference. Post any gateway fees as a clearing-account expense.
In **Payment review**, choose **Completed**, select the payments on the payout,
then match them to the transfer and, when applicable, the fee ledger
transaction. Matching checks the combined provider net and fee amounts
against the existing ledger entries.
For a refund, initiate it in the provider dashboard, then verify the returned
refund reference against the payment in **Payment review**. Enter the amount
from the provider statement, because SSLCommerz's documented refund status
response omits the amount. For a posted sale, link the draft return before
completing it. A fully refunded payment still in review can be resolved there
without creating a sale.

For a live pilot, set `PAYMENT_LIVE_WAREHOUSE` to the participating warehouse
ID, configure that store's live credentials, and run with sandbox mode off.
Enable live payments after completing payment, refund and settlement tests
with that merchant account.
