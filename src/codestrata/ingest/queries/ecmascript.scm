; Shared by JavaScript, TypeScript and TSX. Capture names are explained in parser.py.

(comment) @comment
(ERROR) @error

; Definitions
(function_declaration name: (_) @name) @def.function @function
(generator_function_declaration name: (_) @name) @def.function @function
(class_declaration name: (_) @name) @def.class
(method_definition
  name: [(property_identifier) (private_property_identifier) (string) (number)] @name
) @def.method @function
(variable_declarator
  name: (identifier) @name
  value: [(arrow_function) (function_expression) (generator_function)] @function) @def.function
(variable_declarator name: (identifier) @name value: (class) @named) @def.class
(pair key: [(property_identifier) (string)] @name value: (class) @named) @def.class
(assignment_expression
  left: [(identifier) @name (member_expression property: (_) @name)]
  right: (class) @named) @def.class
(class) @scope.anonymous
(pair
  key: [(property_identifier) (string)] @name
  value: [(arrow_function) (function_expression) (generator_function)] @function) @def.method
(assignment_expression
  left: (identifier) @name
  right: [(arrow_function) (function_expression) (generator_function)] @function) @def.function
; `run()` does not call `api.run = () => {}`, so that is a method.
((assignment_expression
  left: (member_expression property: (_) @name)
  right: [(arrow_function) (function_expression) (generator_function)] @function) @def.method
  (#not-eq? @name "exports"))
((assignment_expression
  left: (member_expression property: (_) @name)
  right: [(arrow_function) (function_expression) (generator_function)] @function) @def.function
  (#eq? @name "exports"))

; ES module exports
(export_statement declaration: (_ name: (_) @export.here))
(export_statement
  declaration: [(lexical_declaration (variable_declarator name: (identifier) @name) @def.export)
                (variable_declaration (variable_declarator name: (identifier) @name) @def.export)])
(export_statement
  declaration: [(lexical_declaration (variable_declarator name: (identifier) @export.here))
                (variable_declaration (variable_declarator name: (identifier) @export.here))])
; `export const { a, b: c } = x`, one level deep
(export_statement declaration: (_ (variable_declarator name: (object_pattern [
  (shorthand_property_identifier_pattern) @name @def.export
  (object_assignment_pattern left: (shorthand_property_identifier_pattern) @name @def.export)
  (pair_pattern value: (identifier) @name @def.export)
  (pair_pattern value: (assignment_pattern left: (identifier) @name @def.export))
  (rest_pattern (identifier) @name @def.export)
]))))
(export_statement declaration: (_ (variable_declarator name: (array_pattern [
  (identifier) @name @def.export
  (assignment_pattern left: (identifier) @name @def.export)
  (rest_pattern (identifier) @name @def.export)
]))))
(export_statement "default") @def.export
(export_statement "default"
  value: [(arrow_function) (function_expression) (generator_function)] @function) @def.function
(export_statement "default" value: (class) @named) @def.class
(export_statement "default" @ref.local declaration: (_ name: (_) @name))
(export_statement "default" @ref.local value: (identifier) @name)
(export_specifier name: (_) @name) @ref.specifier
(export_specifier !alias name: (_) @name) @def.export
(export_specifier alias: (_) @name) @def.export
(export_statement "*" @alias @ref.import source: (_))
(namespace_export (_) @name) @def.export
(namespace_export) @ref.import

; CommonJS exports
((assignment_expression
  left: (member_expression object: (_) @_exports property: (property_identifier) @name)) @def.export
  (#any-of? @_exports "exports" "module.exports"))
((assignment_expression
  left: (member_expression object: (_) @_exports property: (property_identifier) @export.here))
  (#any-of? @_exports "exports" "module.exports"))
((assignment_expression
  left: (member_expression object: (_) @_module property: (property_identifier) @name)) @def.export
  (#eq? @_module "module") (#eq? @name "exports"))
((assignment_expression
  left: (member_expression object: (_) @_module property: (property_identifier) @export.here))
  (#eq? @_module "module") (#eq? @export.here "exports"))
((assignment_expression
  left: (member_expression object: (_) @_exports) right: (identifier) @name @ref.local)
  (#any-of? @_exports "exports" "module.exports"))
((assignment_expression
  left: (member_expression) @_target
  right: [
    (identifier) @name @ref.local
    (object (shorthand_property_identifier) @name @ref.local)
    (object (pair value: (identifier) @name @ref.local))
  ]) (#eq? @_target "module.exports"))

; Imports
(import_statement source: (string) @module) @from
(export_statement source: (string) @module) @from
(import_statement "import" . (string) @module @ref.import)
(import_clause (identifier) @alias @ref.default)
(import_clause (namespace_import (identifier) @alias) @ref.import)
(import_specifier !alias name: (_) @name @alias) @ref.import
(import_specifier name: (_) @name alias: (_) @alias) @ref.import

((call_expression function: [(identifier) (import)] @_load arguments: (arguments) @arguments
) @ref.import (#any-of? @_load "require" "import"))
((variable_declarator
  name: (identifier) @alias
  value: (call_expression
    function: (identifier) @_load
    arguments: (arguments) @arguments)) @ref.import
  (#eq? @_load "require"))
((variable_declarator
  name: (identifier) @alias
  value: (member_expression
    object: (call_expression
      function: (identifier) @_load
      arguments: (arguments) @arguments)
    property: (property_identifier) @name)) @ref.import
  (#eq? @_load "require"))
((variable_declarator
  name: (object_pattern [
    (shorthand_property_identifier_pattern) @name @alias
    (pair_pattern key: (property_identifier) @name value: (identifier) @alias)
  ] @ref.import)
  value: (call_expression
    function: (identifier) @_load
    arguments: (arguments) @arguments))
  (#eq? @_load "require"))

; Calls
((call_expression function: (identifier) @name) @ref.call (#not-eq? @name "require"))
(call_expression function: (super) @name) @ref.call
(call_expression
  function: (member_expression object: (_) @receiver property: (_) @name)) @ref.call
(new_expression constructor: (identifier) @name) @ref.call
(new_expression
  constructor: (member_expression object: (_) @receiver property: (_) @name)) @ref.call
(call_expression function: (_) @callee) @ref.other
(new_expression constructor: (_) @callee) @ref.other
(decorator (identifier) @name) @ref.call
(decorator (member_expression object: (_) @receiver property: (_) @name)) @ref.call

; Names that a function binds
(formal_parameters) @parameters
(arrow_function parameter: (identifier) @parameters)

; Complexity
[
  (if_statement) (for_statement) (for_in_statement) (while_statement) (do_statement)
  (switch_case) (catch_clause) (ternary_expression)
  (binary_expression operator: ["&&" "||" "??"])
] @decision
[
  (if_statement) (for_statement) (for_in_statement) (while_statement) (do_statement)
  (switch_statement) (try_statement)
] @nest
(else_clause (if_statement) @flat)

(regex) @text
(variable_declarator name: (object_pattern) @unpacked value: (this))
(assignment_expression left: (object_pattern) @unpacked right: (this))
