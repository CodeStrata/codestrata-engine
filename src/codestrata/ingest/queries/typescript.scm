; Only valid in the TypeScript and TSX grammars.

(internal_module name: [(identifier) (nested_identifier)] @name) @scope
(module name: (string (string_fragment) @name)) @scope
(module name: [(identifier) (nested_identifier)] @name) @scope
(export_statement declaration: (internal_module name: (identifier) @name)) @def.export

(abstract_class_declaration name: (_) @name) @def.class
(enum_declaration name: (_) @name) @def.class
(interface_declaration name: (_) @name) @def.interface
(type_alias_declaration name: (_) @name) @def.interface
(function_signature name: (_) @name) @def.function @function
(method_signature
  name: [(property_identifier) (private_property_identifier) (string) (number)] @name
) @def.method @function
(abstract_method_signature
  name: [(property_identifier) (private_property_identifier) (string) (number)] @name
) @def.method @function
(public_field_definition
  name: [(property_identifier) (private_property_identifier)] @name
  value: [(arrow_function) (function_expression) (generator_function)] @function) @def.method

(import_require_clause
  (identifier) @alias source: (string) @module) @ref.import

(extends_clause value: [
  (identifier) @name
  (member_expression object: (_) @receiver property: (_) @name)
] @ref.inherit)
(extends_clause value: (_) @ref.base)
([(implements_clause [
    (type_identifier) @name
    (nested_type_identifier module: (_) @receiver name: (_) @name)
    (generic_type name: (type_identifier) @name)
    (generic_type name: (nested_type_identifier module: (_) @receiver name: (_) @name))
  ] @ref.inherit)
  (extends_type_clause [
    (type_identifier) @name
    (nested_type_identifier module: (_) @receiver name: (_) @name)
    (generic_type name: (type_identifier) @name)
    (generic_type name: (nested_type_identifier module: (_) @receiver name: (_) @name))
  ] @ref.inherit)])

; `const { total } = this as Shop`
(variable_declarator name: (object_pattern) @unpacked value: [
  (as_expression . (this))
  (parenthesized_expression (as_expression . (this)))
])
