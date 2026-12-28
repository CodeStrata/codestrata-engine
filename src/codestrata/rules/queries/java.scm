(method_invocation !object name: (_) @name arguments: (argument_list) @arguments) @call
(method_invocation object: (_) @receiver name: (_) @name arguments: (argument_list) @arguments) @call
(object_creation_expression type: (_) @name arguments: (argument_list) @arguments) @new
(variable_declarator name: (_) @name value: (_) @value) @assign
(assignment_expression left: (_) @name right: (_) @value) @assign
(marker_annotation name: (_) @name) @mark
(annotation name: (_) @name) @mark
(formal_parameters) @bind
(enhanced_for_statement name: (_) @bind)
