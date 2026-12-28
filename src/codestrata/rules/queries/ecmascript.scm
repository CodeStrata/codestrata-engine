(call_expression function: (_) @name arguments: (arguments) @arguments) @call
(new_expression constructor: (_) @name arguments: (arguments) @arguments) @new
(variable_declarator name: (_) @name value: (_) @value) @assign
(assignment_expression left: (_) @name right: (_) @value) @assign
(pair key: (_) @name value: (_) @value) @pair
(formal_parameters) @bind
[(arrow_function parameter: (_) @bind) (for_in_statement left: (_) @bind)]
(augmented_assignment_expression left: (_) @bind)
(jsx_attribute (property_identifier) @name (jsx_expression (_) @value)) @pair
