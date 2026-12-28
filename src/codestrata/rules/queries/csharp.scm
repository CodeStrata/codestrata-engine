(invocation_expression function: (_) @name arguments: (argument_list) @arguments) @call
(object_creation_expression type: (_) @name arguments: (argument_list) @arguments) @new
(variable_declarator name: (_) @name (_) @value .) @assign
(assignment_expression left: (_) @name right: (_) @value) @assign
(attribute name: (_) @name) @mark
(attribute (attribute_argument_list (attribute_argument name: (_) @name (_) @value))) @pair
(parameter_list) @bind
(foreach_statement left: (_) @bind)
