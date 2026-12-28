; Capture names are explained in parser.py.

[(line_comment) (block_comment)] @comment
(ERROR) @error

; Definitions
(package_declaration [(identifier) (scoped_identifier)] @name) @scope
(object_creation_expression (class_body) @scope.anonymous)
(enum_constant name: (_) @name body: (_)) @scope
(class_declaration name: (_) @name) @def.class
(enum_declaration name: (_) @name) @def.class
(record_declaration name: (_) @name) @def.class
(interface_declaration name: (_) @name) @def.interface
(annotation_type_declaration name: (_) @name) @def.interface
(method_declaration name: (_) @name) @def.method @function
(constructor_declaration name: (_) @name) @def.method @function
(compact_constructor_declaration name: (_) @name) @def.method @function
(annotation_type_element_declaration name: (_) @name) @def.method @function

(class_declaration (modifiers ["public" "protected"]) name: (_) @export.here)
(enum_declaration (modifiers ["public" "protected"]) name: (_) @export.here)
(record_declaration (modifiers ["public" "protected"]) name: (_) @export.here)
(interface_declaration (modifiers ["public" "protected"]) name: (_) @export.here)
(annotation_type_declaration (modifiers ["public" "protected"]) name: (_) @export.here)
(method_declaration (modifiers ["public" "protected"]) name: (_) @export.here)
(constructor_declaration (modifiers ["public" "protected"]) name: (_) @export.here)
(compact_constructor_declaration (modifiers ["public" "protected"]) name: (_) @export.here)
; Members of an interface are public.
(interface_body (_ name: (_) @export.here))
(annotation_type_body (_ name: (_) @export.here))
(interface_body (method_declaration (modifiers "private") name: (_) @export.hidden))
(method_declaration (modifiers "static") name: (_) @entrypoint (#eq? @entrypoint "main"))

; Imports
(import_declaration
  (scoped_identifier scope: (_) @module name: (_) @name @alias) @ref.import .)
(import_declaration [(identifier) (scoped_identifier)] @module (asterisk) @alias @ref.import)

; Calls
(method_invocation !object name: (_) @name) @ref.call
(method_invocation object: (_) @receiver name: (_) @name) @ref.call
(object_creation_expression type: [
  (type_identifier) @name
  (scoped_type_identifier (_) @receiver (type_identifier) @name .)
  (generic_type (type_identifier) @name)
  (generic_type (scoped_type_identifier (_) @receiver (type_identifier) @name .))
]) @ref.call
(explicit_constructor_invocation constructor: (_) @name) @ref.call
(method_reference . (_) @receiver (identifier) @name .) @ref.call
(method_reference . [
  (identifier) @name
  (type_identifier) @name
  (field_access object: (_) @receiver field: (_) @name)
  (scoped_type_identifier (_) @receiver (type_identifier) @name .)
  (generic_type (type_identifier) @name)
  (generic_type (scoped_type_identifier (_) @receiver (type_identifier) @name .))
] "new") @ref.call
; Each constant calls a constructor of its enum.
(enum_declaration name: (_) @name body: (enum_body (enum_constant) @ref.call))
(marker_annotation name: (identifier) @name) @ref.call
(marker_annotation name: (scoped_identifier scope: (_) @receiver name: (_) @name)) @ref.call
(annotation name: (identifier) @name) @ref.call
(annotation name: (scoped_identifier scope: (_) @receiver name: (_) @name)) @ref.call

; Base types
(superclass [
  (type_identifier) @name
  (scoped_type_identifier (_) @receiver (type_identifier) @name .)
  (generic_type (type_identifier) @name)
  (generic_type (scoped_type_identifier (_) @receiver (type_identifier) @name .))
] @ref.inherit)
([(super_interfaces (type_list [
    (type_identifier) @name
    (scoped_type_identifier (_) @receiver (type_identifier) @name .)
    (generic_type (type_identifier) @name)
    (generic_type (scoped_type_identifier (_) @receiver (type_identifier) @name .))
  ] @ref.inherit))
  (extends_interfaces (type_list [
    (type_identifier) @name
    (scoped_type_identifier (_) @receiver (type_identifier) @name .)
    (generic_type (type_identifier) @name)
    (generic_type (scoped_type_identifier (_) @receiver (type_identifier) @name .))
  ] @ref.inherit))])

; Complexity. A label without a value is `default`.
[
  (if_statement) (for_statement) (enhanced_for_statement) (while_statement) (do_statement)
  (catch_clause) (ternary_expression) (binary_expression operator: ["&&" "||"])
] @decision
(switch_label (_)) @decision
[
  (if_statement) (for_statement) (enhanced_for_statement) (while_statement) (do_statement)
  (switch_expression) (try_statement) (try_with_resources_statement)
] @nest
(if_statement alternative: (if_statement) @flat)
