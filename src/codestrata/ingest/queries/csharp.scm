; Capture names are explained in parser.py.

(comment) @comment
(ERROR) @error

; Definitions
(namespace_declaration name: (_) @name) @scope
(file_scoped_namespace_declaration name: (_) @name) @scope
(class_declaration name: (_) @name) @def.class
(struct_declaration name: (_) @name) @def.class
(record_declaration name: (_) @name) @def.class
(enum_declaration name: (_) @name) @def.class
(interface_declaration name: (_) @name) @def.interface
(delegate_declaration name: (_) @name) @def.interface
(method_declaration name: (_) @name) @def.method @function
(constructor_declaration name: (_) @name) @def.method @function
(destructor_declaration name: (_) @name) @def.method @function
(local_function_statement name: (_) @name) @def.function @function
; Only properties with code of their own.
(property_declaration
  name: (_) @name accessors: (accessor_list (accessor_declaration body: (_)))) @def.method @function
(property_declaration
  name: (_) @name value: (arrow_expression_clause)) @def.method @function

((class_declaration (modifier) @_access name: (_) @export.here)
  (#any-of? @_access "public" "protected"))
((struct_declaration (modifier) @_access name: (_) @export.here)
  (#any-of? @_access "public" "protected"))
((record_declaration (modifier) @_access name: (_) @export.here)
  (#any-of? @_access "public" "protected"))
((enum_declaration (modifier) @_access name: (_) @export.here)
  (#any-of? @_access "public" "protected"))
((interface_declaration (modifier) @_access name: (_) @export.here)
  (#any-of? @_access "public" "protected"))
((delegate_declaration (modifier) @_access name: (_) @export.here)
  (#any-of? @_access "public" "protected"))
((method_declaration (modifier) @_access name: (_) @export.here)
  (#any-of? @_access "public" "protected"))
((constructor_declaration (modifier) @_access name: (_) @export.here)
  (#any-of? @_access "public" "protected"))
((property_declaration (modifier) @_access name: (_) @export.here)
  (#any-of? @_access "public" "protected"))
; `private protected` is visible to subclasses of the same assembly only.
((_ (modifier) @_access (modifier) @_second name: (_) @export.hidden)
  (#any-of? @_access "private" "protected") (#any-of? @_second "private" "protected"))
(interface_declaration body: (declaration_list (method_declaration name: (_) @export.here)))
((interface_declaration
  body: (declaration_list (method_declaration (modifier) @_access name: (_) @export.hidden)))
  (#eq? @_access "private"))
(method_declaration name: (_) @entrypoint (#eq? @entrypoint "Main"))

; Imports. `using N;` binds every type of N, and `using static T;` every member of T.
(using_directive !name [(identifier) (qualified_name) (alias_qualified_name)] @module) @ref.namespace
(using_directive
  name: (_) @alias [
    (identifier)
    (qualified_name name: (identifier))
    (alias_qualified_name name: (identifier))
  ] @module .) @ref.import
(using_directive name: (_) @alias (generic_name . (identifier) @module) .) @ref.import
(using_directive
  name: (_) @alias
  (qualified_name qualifier: (_) @module name: (generic_name . (identifier) @name)) .) @ref.import

; Calls
((invocation_expression function: (identifier) @name) @ref.call (#not-eq? @name "nameof"))
(invocation_expression function: (generic_name . (identifier) @name)) @ref.call
(invocation_expression
  function: (member_access_expression expression: _ @receiver name: (identifier) @name)) @ref.call
(invocation_expression
  function: (member_access_expression
    expression: _ @receiver name: (generic_name . (identifier) @name))) @ref.call
(invocation_expression function: (_) @callee) @ref.other
(object_creation_expression type: [
  (identifier) @name
  (generic_name . (identifier) @name)
  (qualified_name qualifier: (_) @receiver name: (identifier) @name)
  (qualified_name qualifier: (_) @receiver name: (generic_name . (identifier) @name))
  (alias_qualified_name alias: (_) @receiver name: (identifier) @name)
  (alias_qualified_name alias: (_) @receiver name: (generic_name . (identifier) @name))
]) @ref.call
(implicit_object_creation_expression) @ref.new
(constructor_initializer ["base" "this"] @name) @ref.call
(attribute name: (identifier) @name) @ref.call
(attribute name: (qualified_name qualifier: (_) @receiver name: (identifier) @name)) @ref.call

; Names that a function binds
[(parameter_list) (implicit_parameter)] @parameters

; Base types
(base_list [
  (identifier) @name
  (generic_name . (identifier) @name)
  (qualified_name qualifier: (_) @receiver name: (identifier) @name)
  (qualified_name qualifier: (_) @receiver name: (generic_name . (identifier) @name))
  (alias_qualified_name alias: (_) @receiver name: (identifier) @name)
  (alias_qualified_name alias: (_) @receiver name: (generic_name . (identifier) @name))
  (primary_constructor_base_type type: (identifier) @name)
  (primary_constructor_base_type type: (generic_name . (identifier) @name))
  (primary_constructor_base_type
    type: (qualified_name qualifier: (_) @receiver name: (identifier) @name))
  (primary_constructor_base_type type: (qualified_name
    qualifier: (_) @receiver name: (generic_name . (identifier) @name)))
  (primary_constructor_base_type
    type: (alias_qualified_name alias: (_) @receiver name: (identifier) @name))
  (primary_constructor_base_type type: (alias_qualified_name
    alias: (_) @receiver name: (generic_name . (identifier) @name)))
] @ref.inherit)

; Complexity
[
  (if_statement) (for_statement) (foreach_statement) (while_statement) (do_statement)
  (catch_clause) (conditional_expression) (binary_expression operator: ["&&" "||" "??"])
] @decision
(switch_section "case") @decision
((switch_expression_arm . (_) @_pattern) @decision (#not-eq? @_pattern "_"))
[
  (if_statement) (for_statement) (foreach_statement) (while_statement) (do_statement)
  (switch_statement) (switch_expression) (try_statement)
] @nest
(if_statement alternative: (if_statement) @flat)

; A backslash or a quote in these does not mean what it means in other texts.
(verbatim_string_literal) @text
(raw_string_literal) @text
