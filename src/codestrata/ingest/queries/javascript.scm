; Only valid in the JavaScript grammar.

(field_definition
  property: [(property_identifier) (private_property_identifier)] @name
  value: [(arrow_function) (function_expression) (generator_function)] @function) @def.method
(class_heritage [
  (identifier) @name
  (member_expression object: (_) @receiver property: (_) @name)
] @ref.inherit)
(class_heritage (_) @ref.base)
