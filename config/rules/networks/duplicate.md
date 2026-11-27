# Duplicate processing

The cardholder says they were charged more than once for one purchase. Written for ChargeResolve as general guidance in the spirit of the card networks' published rules; it is not any issuer's own decision rules.

## What answers the dispute

The merchant answers by showing each charge was for a separate purchase: two orders, placed separately, each with its own items and delivery.

## The other charge

Give the other charge's id itself in duplicate_charge_id, citing that charge. In duplicate_charge_explanation, say which order each charge paid for, when each order was placed, and that each was fulfilled.

## Separate orders

Cite both orders: their ids, dates, and items. Two orders for the same amount on nearby days are still separate purchases when each was placed and delivered on its own.

## When not to respond

When the same order was charged twice and the second charge was never refunded, the cardholder was charged in error. Accept the dispute and refund rather than contest it.
