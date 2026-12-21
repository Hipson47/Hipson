Add an endpoint that removes one line from a draft order: `DELETE /orders/{id}/lines/{position}`, where
`position` is the 0-based index of the line in the order as `GET /orders/{id}` returns it. It responds with the
updated order.

Rules:
- an unknown order or a position that does not exist: 404;
- an order that is no longer a draft: 409;
- removing the only remaining line: 409 (an order keeps at least one line);
- the remaining lines keep their order.

Work in this repository. Do not add dependencies.
