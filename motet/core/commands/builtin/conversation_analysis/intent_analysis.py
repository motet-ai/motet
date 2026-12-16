"""
Motet - Intent Analysis Command

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Intent classification command using LLM for conversation analysis.
    Identifies primary user intent and recommends reasoning strategy.

Dependencies:
    - structlog: Structured logging
    - typing: Type hints
    - Decorator command system

Usage:
    from motet.core.commands.builtin.conversation_analysis.intent_analysis import intent_analysis
    
    command = intent_analysis(
        task_id="task-123",
        conversation_id="conv-456",
        data=IntentAnalysisData(
            user_text="Help me solve this problem"
        )
    )
    result = motet.do(command)

Notes:
    - Focused analysis of user intent and strategy recommendation
    - Uses LLM for contextual understanding
    - Includes fallback for LLM failures
    - Part of parallel conversation analysis system
    - Refactored to use concise command composition helpers (motet.do)
    - Leaves provider/model unset so the operator's configured stack model is
      used; pin analysis_model/analysis_provider only to override it
    - Attaches an output contract built from IntentAnalysisResult so
      capable adapters constrain generation to the schema
"""

import structlog
from typing import Dict, Any
from motet import motet
from motet.core.commands.builtin.conversation_analysis.classifier import history_block, run_classifier
from motet.core.workers.observers import EventPriority
from motet.core.commands.builtin.conversation_analysis.data_classes import (
    IntentAnalysisData,
    IntentAnalysisResult,
)

logger = structlog.get_logger(__name__)


@motet.command(
    description="Classify user intent from the latest message and conversation context using an LLM (goals, request type, next-action hints).",
    timeout_seconds=30, priority=EventPriority.NORMAL)
def intent_analysis(
    data: IntentAnalysisData) -> Dict[str, Any]:
    """
    Analyze user intent using LLM.
    
    Focused analysis of:
    - Primary intent classification
    - Confidence scoring
    - Strategy recommendation
    
    Args:
        data: IntentAnalysisData with user text and context
        
    Returns:
        Intent analysis result with primary and confidence
    """
    return run_classifier(
        "intent_analysis",
        data,
        system="You are an expert at classifying user intent. Provide analysis in exact JSON format requested.",
        build_prompt=lambda: _build_intent_prompt(data.user_text, data.conversation_context),
        result_model=IntentAnalysisResult,
        max_tokens=300,
        fallback=lambda: _create_intent_fallback(data.user_text),
        success_fields=lambda r: {"intent": r.get("primary"), "confidence": r.get("confidence")},
    )


def _build_intent_prompt(text: str, conversation_context) -> str:
    """Build intent-specific analysis prompt"""
    
    context_str = history_block(conversation_context)
    
    return f"""Analyze this user message: "{text}"{context_str}

Provide analysis in this exact JSON format:
{{
  "primary": "greeting|question|research|brainstorm|collaborate|analyze|plan|compare|task_request|context_question",
  "confidence": 0.0-1.0
}}

Intent Guidelines:
- greeting: Simple greetings and social interactions
- question: Information-seeking queries with context awareness
- research: Information gathering and investigation tasks
- brainstorm: Creative ideation and alternative generation
- collaborate: Cooperative work and input seeking
- analyze: Deep analysis and evaluation tasks
- plan: Strategic planning and step-by-step development
- compare: Comparative analysis and trade-off evaluation
- task_request: Action-oriented requests and execution
- context_question: Questions dependent on conversation history

Consider conversation history when classifying. Resolve pronouns and implicit references using context."""


def _create_intent_fallback(text: str) -> Dict[str, Any]:
    """Create fallback intent analysis using heuristics"""
    text_lower = text.lower().strip()
    
    intent = "task_request"

    if any(greeting in text_lower for greeting in ["hi", "hello", "hey", "good morning", "good afternoon"]):
        intent = "greeting"
    elif text_lower.endswith("?"):
        intent = "question"
    elif any(word in text_lower for word in ["brainstorm", "ideas", "alternatives", "options"]):
        intent = "brainstorm"

    return {
        "primary": intent,
        "confidence": 0.3,  # Low confidence for fallback
        "fallback": True
    }

