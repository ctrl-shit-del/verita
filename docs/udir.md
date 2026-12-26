# The UDIR adapter: what is verified and what is not

UDIR (Unified Dispute and Issue Resolution) is NPCI's system for UPI complaints. Its API specification goes to member
banks and PSPs, not to the public. `verita_disputes/udir.py` is built from public sources only, and has only ever
talked to the mock server in `udir_mock.py`.

**Don't connect it to anything real before checking every UNVERIFIED line below against the specification your sponsor
bank or NPCI gives you.** The rest of Verita uses the `DisputePortal` interface (`portals.py`), so replacing this
adapter changes nothing else.

Sources, as read on 26 December 2026:

| Key | Source |
| --- | --- |
| Oracle | [Oracle Banking Payments, UPI UDIR](https://docs.oracle.com/en/industries/financial-services/banking-payments/14.8.0.0.0/payrn/upi-unified-dispute-and-issue-resolution-udir.html) |
| Google | [Google Cloud payment gateway, issuer switch API](https://pkg.go.dev/google.golang.org/genproto/googleapis/cloud/paymentgateway/issuerswitch/v1) |
| Juspay | [Juspay UPI documentation, raising a complaint](https://juspay.io/in/docs/upi-consumer-stack/docs/complaints-udir/complaint-raise) and the pages on resolving one and on its status |
| NPCI | [UPI Consolidated Circular NPCI/UPI/CC/01, 2026](https://www.npci.org.in/uploads/UPI_Consolidated_Circular_f9c023a0ef.pdf), clauses 31 to 33. Its site refuses automated reading, so this was read as a search engine shows it: check the original |
| RBI | RBI/DPSS/2026-27/484, Table 1, as kept in `policies/regulatory/rbi-dpcp-2026.yaml` |

These are other companies' descriptions of UDIR, except for NPCI's circular and RBI's Directions.

## Verified in a public source

| What | Source |
| --- | --- |
| `ReqComplaint` raises a complaint and `RespComplaint` answers it, between the payer PSP, NPCI and the bank concerned | Oracle |
| `ReqChkTxn` / `RespChkTxn` ask for a transaction's state in this flow | Oracle |
| `RespComplaint` also carries later status updates to the PSP and the other bank | Oracle |
| The fields `reqAdjAmount`, `adjFlag`, `adjCode`, `adjRefID`, `adjRemarks`, `adjTs` and `crn` | Google |
| `reqAdjFlag`, `reqAdjCode` and `reqAdjAmount` when raising | Juspay |
| A complaint is raised with the flag `RAISE` | Google |
| Reasons for raising: `BENEFICIARY_ACCOUNT_NOT_CREDITED`, `MERCHANT_NOT_RECEIVED_CONFIRMATION`, `CUSTOMER_ACCOUNT_NOT_REVERSED` and others, by name | Google |
| Ways of resolving: `DEBIT_REVERSAL_CONFIRMATION`, `TRANSACTION_CREDIT_CONFIRMATION`, `RETURN`, `REFUND_REVERSAL_CONFIRMATION`, by name | Google |
| Results `SUCCESS` and `FAILURE` | Google |
| Statuses `OPEN`, `PENDING`, `CLOSED`, `FAILURE` | Juspay |
| The CRN has 14 to 16 letters and digits | Juspay |
| Payer PSPs must let customers raise complaints in the app and show their status through the UDIR APIs | NPCI 32.5 |
| Members must respond to complaints and settle them within the prescribed time | NPCI 32.7, 33.1 |
| The turnaround times and compensation used for the clock (T+1, T+5, ₹100 a day) | RBI |

## UNVERIFIED

Each of these is also marked in the code.

| # | What | What the code does now |
| --- | --- | --- |
| 1 | Transport | JSON over HTTPS. The real messages are XML, signed, between a member's certified endpoints |
| 2 | Paths and message layout | One path per message name; `head.orgId`, `txn.id` and `txn.custRef` are our guesses |
| 3 | Short codes on the wire | Sample messages show codes such as `U010` and `PBRB`. No public source ties them to the reason names, so the names are sent |
| 4 | That the reasons and resolutions listed are complete | An unknown resolution is shown as it came |
| 5 | That repeating a `txn.id` returns the same complaint | Assumed. A second complaint for a payment with an open one is assumed to return the open one |
| 6 | Looking a complaint up by the id it was raised with (`find`) | Assumed, to settle a raise whose answer got lost |
| 7 | A response deadline that comes with a complaint (`responseDueBy`) | Used when present; it can only make the case's deadline stricter |
| 8 | NPCI's response times | Not public. The mock's 2 days are made up |
| 9 | Who raised a complaint (`initiatedBy`) | Our own field |
| 10 | The kind of payment on an inbound complaint (`rail`) | Our own field. Without a known one, a complaint that matches no case is skipped and recorded in evidence |
| 11 | Answering a complaint (`RespondComplaint`) | The message name and its fields are made up |
| 12 | Withdrawing a complaint (`CloseComplaint`) | The same, and so is the rule that only whoever raised it can withdraw it |
| 13 | Listing changes (`ListComplaints`) | Made up. NPCI sends changes to the member; this stands for reading what arrived |
| 14 | The longest remark allowed | 250 characters |
| 15 | Which HTTP answers mean "refused" | Any 4xx except 408, 409 and 429. Every other failure of a write counts as "it may have been accepted" |

Two rules are known only second-hand and are **not** enforced: a complaint can be raised from 5 minutes after the
payment (Juspay), and chargebacks close after 45 days (a blog post about NPCI's circular OC 198).

## How Verita uses a portal

- Raising, answering and withdrawing are governed actions, with policies in `policies/disputes/`. Raising asks for
  information, so it can run on its own. An answer or a withdrawal needs a second person.
- A lost answer is never sent again: the request waits in *needs reconciliation*, and the reviewer can ask the portal.
- Inbound complaints join the case for the same payment, by UTR or RRN.
- The case page shows the portal's status and deadline. The earlier of the two deadlines counts; compensation always
  follows the regulation.
- What a portal says never moves money. Only the source files decide what happened.
