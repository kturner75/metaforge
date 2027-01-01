"""Expression DSL for MetaForge validation and defaulting.

This module provides:
- FunctionRegistry: Registry for expression functions
- Lexer: Tokenizes expression strings
- Parser: Produces AST from tokens
- Evaluator: Evaluates AST against a context
"""

from metaforge.validation.expressions.evaluator import (
    EvaluationContext,
    EvaluationError,
    Evaluator,
    QueryFunctionError,
    evaluate,
    evaluate_bool,
    evaluate_rule,
    rule_holds,
)
from metaforge.validation.expressions.functions import (
    QUERY_FUNCTIONS,
    FunctionCategory,
    FunctionDefinition,
    FunctionParameter,
    FunctionRegistry,
)
from metaforge.validation.expressions.lexer import Lexer, LexerError, Token, TokenType
from metaforge.validation.expressions.parser import (
    ASTNode,
    ArrayLiteral,
    BinaryOp,
    FunctionCall,
    Identifier,
    IndexAccess,
    Literal,
    MemberAccess,
    ObjectLiteral,
    ParseError,
    Parser,
    UnaryOp,
    parse,
)
from metaforge.validation.expressions.references import referenced_fields

__all__ = [
    # Evaluator
    "EvaluationContext",
    "EvaluationError",
    "Evaluator",
    "QueryFunctionError",
    "evaluate",
    "evaluate_bool",
    "evaluate_rule",
    "rule_holds",
    # Functions
    "QUERY_FUNCTIONS",
    "FunctionCategory",
    "FunctionDefinition",
    "FunctionParameter",
    "FunctionRegistry",
    # Lexer
    "Lexer",
    "LexerError",
    "Token",
    "TokenType",
    # Parser
    "ASTNode",
    "ArrayLiteral",
    "BinaryOp",
    "FunctionCall",
    "Identifier",
    "IndexAccess",
    "Literal",
    "MemberAccess",
    "ObjectLiteral",
    "ParseError",
    "Parser",
    "UnaryOp",
    "parse",
    # References
    "referenced_fields",
]
