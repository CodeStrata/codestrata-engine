; Capture names are explained in parser.py.

(comment) @comment
(expression_statement (string) @text)
(ERROR) @error

; Definitions
(function_definition name: (identifier) @name) @def.function @function
(decorated_definition
  definition: (function_definition name: (identifier) @name) @function) @def.function
(class_definition name: (identifier) @name) @def.class
(decorated_definition definition: (class_definition name: (identifier) @name)) @def.class

(module (function_definition name: (identifier) @entrypoint (#eq? @entrypoint "main")))
(module (decorated_definition
  definition: (function_definition name: (identifier) @entrypoint (#eq? @entrypoint "main"))))

(module (expression_statement [
  (assignment left: (identifier) @_all
    right: [(list (string (string_content) @export.name)) (tuple (string (string_content) @export.name))])
  (augmented_assignment left: (identifier) @_all
    right: [(list (string (string_content) @export.name)) (tuple (string (string_content) @export.name))])
  ] (#eq? @_all "__all__")))

; Imports
(import_statement name: (dotted_name) @module @alias @ref.import)
(import_statement
  name: (aliased_import name: (dotted_name) @module alias: (identifier) @alias) @ref.import)
(import_from_statement module_name: (_) @module name: (dotted_name) @name @alias @ref.import)
(import_from_statement
  module_name: (_) @module
  name: (aliased_import name: (dotted_name) @name alias: (identifier) @alias) @ref.import)
(import_from_statement module_name: (_) @module (wildcard_import) @alias @ref.import)

; Calls
(call function: (identifier) @name) @ref.call
(call function: (attribute object: (_) @receiver attribute: (identifier) @name)) @ref.call
(call function: (_) @callee) @ref.other
(decorator (identifier) @name) @ref.call
(decorator (attribute object: (_) @receiver attribute: (identifier) @name)) @ref.call

; Names that a function binds
[(parameters) (lambda_parameters)] @parameters

; Base classes
(class_definition superclasses: (argument_list [
  (identifier) @name
  (attribute object: (_) @receiver attribute: (identifier) @name)
  (subscript value: (identifier) @name)
  (subscript value: (attribute object: (_) @receiver attribute: (identifier) @name))
] @ref.inherit))
(class_definition superclasses: (argument_list (_) @ref.base))

; Complexity
[
  (if_statement) (elif_clause) (for_statement) (while_statement) (except_clause)
  (conditional_expression) (boolean_operator) (for_in_clause) (if_clause)
] @decision
((case_clause (case_pattern) @_pattern) @decision (#not-eq? @_pattern "_"))
[
  (if_statement) (for_statement) (while_statement) (try_statement) (with_statement)
  (match_statement)
] @nest
