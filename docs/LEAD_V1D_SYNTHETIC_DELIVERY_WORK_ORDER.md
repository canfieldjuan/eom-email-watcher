# V1d offline Email Watcher form delivery

**Proposed work order.** Email Watcher owns the sender path. Lead Intake owns
the receiving and one-lead assertions. This slice moves one synthetic form
notification from the Email Watcher queue through the merged V1c receiver to
one canonical lead. It follows the
[accepted delivery plan at c9a3f11](https://github.com/canfieldjuan/connect-automate/blob/c9a3f11839a2e70400b194a61b15948c97e0ee94/docs/contracts/LEAD-FIRST-PROOF-AMENDMENT.md#work-order)
and [V1c recovery PR 120](https://github.com/canfieldjuan/connect-automate/pull/120).
The work order needs independent review and exact-revision acceptance before
an implementation PR.

## Current owners and gap

Email Watcher base `e0ec48dc816bb32ad496fc765ecbb785fc004fab` and receiver
base `715ec9dd935c98365a4c65b1c511fe019f147445` are the proof inputs.
No existing packaged or installed cross-app proof has been established.

| Owner at those revisions | Reuse and gap |
| --- | --- |
| EW `db.py:14129-14157`, `engine_api.py:5118-5164,5426-5441` | Reuse the fire, attempt and queue pump, its scoped rule/version, due-work selection and exact invocation recovery. The inspected production fire starts from analysis completion. Add a body-only synthetic fixture admission at the existing event/rule owner so this proof has no followed-thread or model-analysis prerequisite. Preserve the existing queue identity and dispatch owner. |
| EW `engine_api.py:4730-4756,4777-4823`, `db.py:11236` | The generic artifact path opens a stored attachment before fetching content. Add a closed intake source variant at the producer and dispatch owner. A body source does not create a fake attachment row or borrow the attachment content loader. |
| EW `gmail.py:515-522,1048-1134`, `mime.py:261-302`, `body_state.py:157-176,196-225` | Reuse scoped account/message identity and request handling. Metadata headers collapse repeat occurrences and the followed-body path normalizes output. Add a bounded exact-raw reader in the Gmail gateway and an in-memory DKIM/MIME boundary. Keep followed-body capture and attachment behavior on their current paths. |
| EW `removal.py:387-433` | Reuse the durable removal target/cutoff owner. Bind intake reconciliation to the existing physical source and original capture cutoff. |
| CA `lead_intake/source.py:141-183,216-230`, `auth.py:129-151`, `custody_store.py:142-179`, `custody_handoff.py:264,323,386` | Reuse the closed V2 source, canonical signer, prepared custody, no-action managed receiver, canonical parser and recovery. EW `pyproject.toml:8` pins an older Automate revision. The implementation proof must explicitly select the reviewed CA commit and show the resolved pin. A runtime dependency change, if needed, belongs in that implementation diff with its own parity evidence. |

The executable baseline probe must demonstrate that EW cannot yet deliver the
selected synthetic body through its real queue to the merged V1c receiver.
Record where the path stops. Fixture preparation, key generation and the
Lead Intake harness belong to the offline test environment.

## Required path

1. **Select and reserve.** Admit one explicitly configured synthetic message
   under its verified mailbox identity, exact sender selector and rule
   revision, using metadata only. Bind the physical source, event, rule and
   route to the existing prepare/control artifact. Persist the operation
   references in the EW queue before a capture can start. Validate the
   receiver reservation, quota, route, current fence and scope before reading
   raw bytes. A denied/uncertain prepare, revoked selection, changed mailbox
   identity or expired reservation cannot start a body capture. Recheck the
   existing authority after relevant waits before effects.
2. **Authenticate and select the form.** The offline capture adapter supplies
   exact RFC 5322 message bytes and scoped provider observations for that
   message. The later Gmail equivalent is the documented RAW response,
   with validated ID, mailbox and folder/label evidence. Reuse existing
   dispatch and receiver budgets. In this proof cap decoded RAW ingress at
   the existing V1c `MAX_SOURCE_BYTES` of 2,097,152 octets, with bounded
   transport/JSON and base64url decoding before buffering or parsing excess
   input. Apply V1c's independent signed envelope and decoded form limits
   before upload. [Gmail Message resource](https://developers.google.com/workspace/gmail/api/reference/rest/v1/users.messages)
3. **Keep authentication at the sender owner.** EW verifies the exact raw
   message with an audited DKIM implementation. The first candidate to
   qualify is [dkimpy 1.1.8](https://pypi.org/project/dkimpy/1.1.8/) with
   a fixture-only resolver that answers only the configured signing domain
   and selector from local test keys. Before adding a dependency, review
   the pinned source, verify that the API binds coverage to the particular
   verified signature, and record the dependency digest and same-byte
   Linux/Windows controls. Use a structured MIME parser and strict
   transfer decoding. The verifier must authenticate the expected domain,
   the actual singleton From, the top-level MIME fields that control
   interpretation and the full relevant body. Preserve repeatable
   headers and their order. Treat Return-Path as an independent pinned
   selection check. A message-supplied authentication header confers
   no authority. Missing, wrong, changed or ambiguous evidence is a typed
   refusal. Resolver timeout, response and work limits must fit the existing
   dispatch budget and be exercised by the fixture resolver. Public DNS
   belongs to V1e's separately authorized run. [DKIM coverage and canonicalization](https://www.rfc-editor.org/rfc/rfc6376.html#section-3.4)
4. **Prove coverage of the interpreted bytes.** Use one synthetic root
   `text/plain; charset=utf-8` MIME body with base64 transfer encoding and
   signed structural headers. Identify that root part by the stable raw-MIME
   path `1`, independently of the Gmail parsed-payload part ID. The fixture
   must show that wire whitespace changes which DKIM canonicalizes away
   leave every transfer-decoded byte unchanged. A signature over only a
   prefix cannot qualify. Refuse malformed or ambiguous MIME, an unexpected
   template/part or any attachment-bearing fixture before signing and
   uploading it, and discard the raw response. The raw export can include
   attachments in an unexpected message and is handled as transient private
   input. Use the V1c parser for fields after handoff. Feed the exact decoded
   form bytes and their digest, template, raw-message digest and the actual
   verified signer domain/selector into its closed source V2 model. Use
   canonical payload/signing helpers and temporary source keys distinct
   from the fixture DKIM keys.
5. **Dispatch and recover through the existing owners.** Use the existing
   Connect v2 job encoding and queue/reconciliation path. An unregistered
   test adapter invokes the real CA custody and no-action workflow/lead
   owners in an isolated test process; only mailbox/selector lookup and
   external transport are fixture boundaries. Pin the receiver and
   deployment scope and exercise current test authority at each operation.
   Distinguish reservation from custody and custody from completed lead.
   Keep only the closed metadata references and hashes needed for retry
   in EW. Raw mail, decoded body and signed upload artifact live only
   in memory on the sender. After unknown delivery, reconcile the exact
   existing job first. Recover committed custody by reference. Missing
   transient bytes after restart produce a typed loss only after resolving
   custody and its fence. An elapsed, open, noncustodied capture uses the
   existing `expired_unfenced`/settlement path. Preserve scope, signed
   identity, event, capture cutoff, digests, and operation IDs without
   initiating a new capture to resolve a retry.
6. **Exercise removal at the existing cutoff.** Preserve the original
   physical identity and capture cutoff from EW removal into CA's source
   purge owner in the offline proof. Demonstrate removal before late
   upload and removal after custody, including another event for the
   same physical message and a later capture outside the cutoff. Keep
   authentic proof of an already committed lead reference, and prevent
   completion from unavailable source when the lead is still missing.
   Disable the intake route on rollback and retain reconciliation references.

## Constraints and boundaries

| Constraint | What it costs and why it is needed |
| --- | --- |
| One selected body-only synthetic template | The proof does not qualify arbitrary layouts, attachments or a real sender. Guessing MIME parts could capture unrelated content. One base64-carried fixture proves exact decoded bytes across allowed DKIM canonicalization. V1e privately verifies the real selected template and its actual coverage before using it. |
| Bounded RAW capture and existing V1c budgets | Oversize complete raw responses, including ones with small selected parts, fail this proof's reader budget. DKIM must inspect the raw message and a cap applied only after MIME extraction leaves the larger untrusted response buffered. Use the existing receiver byte budget in this isolated path and prove boundaries. Any later changes for a selected real input need their own evidence. |
| Prepare before capture and no EW retry body | A receiver failure can leave a capture lost before custody. A durable sender-side copy would persist a body that does not belong in followed-thread storage. A pinned reservation plus authoritative reference recovery protects scope and survives a completed custody commit without rereading mail. |
| Exact signature, part and route | An otherwise valid signature for an unexpected domain, a partial body or an unsigned interpreting header fails admission. The submitted contact address, copied verdict and receiver readiness cannot establish message authority. Reuse closed typed boundaries and the actual cryptographic verifier and parser. |
| Offline fixture authority | Actual Gmail account identity, raw format behavior, public DNS, protected machine delegation and installed provider behavior remain unqualified. Fixture trust is scoped to the isolated proof. A shipping or live route cannot be qualified by substituting that trust. |

Native sign-in, Windows Hello, Gmail access, public DNS, live receiver
activation and restore unlock remain held. No shipping activation or
entitlement policy, UI or model work belongs in V1d. V1e owns the separately
authorized real-message run. The final documentation diff is one proposed
work order and carries no source, dependency, rule, profile or settings changes.

## Verification and exit

- Prove one synthetic metadata event, one prepare, one transient capture,
  one upload and one durable lead through the real EW queue and pinned CA
  stores. Verify the private fields and initial `NEEDS_REVIEW`. Reopen
  both apps' proof stores, retry by reference and obtain the same lead.
  Trace no mailbox mutation, attachment fetch, rendering, action dispatch or
  sender body copy in DB, spool, retries, logs, and artifact directories.
- Compare the baseline and final outcomes. Probe wrong account/folder/sender,
  changed rule/route/fence, prepare rejection, deadline boundary during a
  wait, wrong/expired reservation, invalid DKIM, missing/rotated keys,
  timeout/oversize resolver responses, unsigned interpreted fields, appended
  unsigned data, altered MIME, duplicate singleton/valid repeatable headers,
  boundary sizes and malformed transfers. Confirm an accepted lead with
  exact Unicode and message whitespace. One explicit refused case per
  changed guard must kill its neutralizing mutant under process caps.
- Exercise both orderings of capture vs expiry, upload vs settle, and upload
  vs removal. Inject stops before/after intent, capture, upload, custody,
  workflow and lead acknowledgments. Recover concurrent/same-message
  deliveries and a changed payload. A same-source retry returns the same
  lead, a conflicting binding refuses, independent messages with equal
  fields stay distinct, and unknown upload state remains unresolved until
  authoritative reconciliation. Reuse V1c's commit-order and source-expiry
  coverage. Keep adjacent attachment, follow/body storage and queue tests
  green, and run the cross-app proof in Windows and Linux CI.
- Seal synthetic-only evidence with actual pin, test commands and tree
  hashes. Verify link targets and docs-only scope for this proposal.
  **Not done for executable V1d.** Review and work-order acceptance remain
  ahead of implementation.
