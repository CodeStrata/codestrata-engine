; Capture names are explained in parser.py.

(comment) @comment
(ERROR) @error

; Definitions
(namespace_definition name: (_) @name) @scope
(object_creation_expression (anonymous_class) @scope.anonymous)
(function_definition name: (_) @name @export.here) @def.function @function
(class_declaration name: (_) @name @export.here) @def.class
(trait_declaration name: (_) @name @export.here) @def.class
(enum_declaration name: (_) @name @export.here) @def.class
(interface_declaration name: (_) @name @export.here) @def.interface
(method_declaration name: (_) @name @export.here) @def.method @function
((method_declaration (visibility_modifier) @_access name: (_) @export.hidden)
  (#eq? @_access "private"))

; Imports
(namespace_use_declaration (namespace_name) @module body: (_)) @from
(namespace_use_clause (qualified_name prefix: (_) @module (name) @name @alias) !alias) @ref.import
(namespace_use_clause
  (qualified_name prefix: (_) @module (name) @name) alias: (_) @alias) @ref.import
(namespace_use_clause (qualified_name . "\\" . (name) @module @alias) !alias) @ref.import
(namespace_use_clause
  (qualified_name . "\\" . (name) @module) alias: (_) @alias) @ref.import
(namespace_use_declaration (namespace_use_clause . (name) @module @alias !alias) @ref.import)
(namespace_use_declaration
  (namespace_use_clause . (name) @module alias: (_) @alias) @ref.import)
(namespace_use_group (namespace_use_clause . (name) @name @alias !alias) @ref.import)
(namespace_use_group (namespace_use_clause . (name) @name alias: (_) @alias) @ref.import)

(require_expression (_) @module) @ref.file
(require_once_expression (_) @module) @ref.file
(include_expression (_) @module) @ref.file
(include_once_expression (_) @module) @ref.file

; Calls
(function_call_expression function: (name) @name) @ref.call
(function_call_expression function: (qualified_name (name) @name)) @ref.call
(function_call_expression function: (_) @callee) @ref.other
(member_call_expression object: (_) @receiver name: (name) @name) @ref.call
(nullsafe_member_call_expression object: (_) @receiver name: (name) @name) @ref.call
(scoped_call_expression scope: (_) @receiver name: (name) @name) @ref.call
(member_call_expression name: (_) @callee) @ref.other
(nullsafe_member_call_expression name: (_) @callee) @ref.other
(scoped_call_expression name: (_) @callee) @ref.other
(object_creation_expression "new" . (_) @callee) @ref.other
(object_creation_expression (name) @name) @ref.call
(object_creation_expression (qualified_name (name) @name)) @ref.call
(attribute (name) @name) @ref.call
(attribute (qualified_name (name) @name)) @ref.call

; Base types and traits
(base_clause [(name) @name (qualified_name (name) @name)] @ref.inherit)
(class_interface_clause [(name) @name (qualified_name (name) @name)] @ref.inherit)
(use_declaration [(name) @name (qualified_name (name) @name)] @ref.inherit)

; Complexity
[
  (if_statement) (else_if_clause) (for_statement) (foreach_statement) (while_statement)
  (do_statement) (case_statement) (match_conditional_expression) (catch_clause)
  (conditional_expression) (binary_expression operator: ["&&" "||" "??" "and" "or"])
] @decision
[
  (if_statement) (for_statement) (foreach_statement) (while_statement) (do_statement)
  (switch_statement) (match_expression) (try_statement)
] @nest
(else_clause (if_statement) @flat)
