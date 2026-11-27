# Credit not processed

The cardholder says they returned goods, or cancelled, and the merchant hasn't refunded them. Written for ChargeResolve as general guidance in the spirit of the card networks' published rules; it is not any issuer's own decision rules.

## What answers the dispute

The merchant answers by showing either that the credit was already given, or that no credit is owed under the policy the cardholder accepted. Evidence that the returned goods never reached the merchant shows no credit is owed yet.

## Credit already given

Show the refund: its date, amount, and the order it was for. A refund dated before the dispute was opened answers the dispute. Put it in uncategorized_text, citing the refund record.

## Returns that never arrived

When a return label was created but the merchant never received the goods, explain in refund_refusal_explanation why no refund was given, citing the return record: when it was started, and that nothing was received.

## Refund policy and its disclosure

Give the return and refund policy in refund_policy, quoting the version in force. In refund_policy_disclosure, say how and when the cardholder accepted it, such as at checkout on a given date, citing the policy and the order.

## When not to respond

When the merchant received the returned goods and has not refunded them, the cardholder is owed the credit. Accept the dispute rather than contest it.
