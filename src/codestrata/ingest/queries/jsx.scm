; For JavaScript and TSX. A capitalized or dotted element calls a component.

([
  (jsx_opening_element name: (identifier) @name)
  (jsx_self_closing_element name: (identifier) @name)
] @ref.call (#match? @name "^[A-Z]"))
[
  (jsx_opening_element name: (member_expression object: (_) @receiver property: (_) @name))
  (jsx_self_closing_element name: (member_expression object: (_) @receiver property: (_) @name))
] @ref.call
