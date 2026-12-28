(function_call_expression function: (_) @name arguments: (arguments) @arguments) @call
(member_call_expression object: (_) @receiver name: (_) @name arguments: (arguments) @arguments) @call
(nullsafe_member_call_expression object: (_) @receiver name: (_) @name arguments: (arguments) @arguments) @call
(scoped_call_expression scope: (_) @receiver name: (_) @name arguments: (arguments) @arguments) @call
(object_creation_expression (name) @name (arguments) @arguments) @new
(object_creation_expression (qualified_name) @name (arguments) @arguments) @new
(assignment_expression left: (_) @name right: (_) @value) @assign
(array_element_initializer (_) @name (_) @value) @pair
[
  (include_expression (_) @value) (include_once_expression (_) @value)
  (require_expression (_) @value) (require_once_expression (_) @value)
] @include
(echo_statement (_) @value) @echo
(attribute (name) @name) @mark
(formal_parameters) @bind
(augmented_assignment_expression left: (_) @bind)
(foreach_statement (_) (_) @bind)
