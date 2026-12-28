; Captures: the kind of site, and in it `name`, `receiver`, `arguments` and `value`. See sites.py.
(call function: (_) @name arguments: (argument_list) @arguments) @call
(decorator [(identifier) (attribute)] @name) @mark
(decorator (call function: (_) @name)) @mark
(assignment left: (_) @name right: (_) @value) @assign
(pair key: (_) @name value: (_) @value) @pair

; Other ways to give a name a value
[(parameters) (lambda_parameters) (as_pattern_target)] @bind
[(augmented_assignment left: (_) @bind) (for_statement left: (_) @bind)]
[(for_in_clause left: (_) @bind) (named_expression name: (_) @bind)]
