"""
Motet - Context Analysis Command

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Context dependency analysis command using LLM.
    Identifies missing information, clarification needs, and resolves references.

Dependencies:
    - structlog: Structured logging
    - typing: Type hints
    - Decorator command system

Usage:
    from motet.core.commands.builtin.conversation_analysis.context_analysis import context_analysis
    
    command = context_analysis(
        task_id="task-123",
        conversation_id="conv-456",
        data=ContextAnalysisData(
            user_text="Can you explain that again?",
            conversation_context=[...],
            analysis_model="gpt-4o-mini"
        )
    )
    result = motet.do(command)

Notes:
    - Identifies context dependencies and missing information
    - Uses LLM for reference resolution
    - Includes fallback for LLM failures
    - Part of parallel conversation analysis system
    - Refactored to use concise command composition helpers (motet.do)
    - Leaves provider/model unset so the operator's configured stack model is
      used; pin analysis_model/analysis_provider only to override it
    - Attaches an output contract so capable adapters constrain
      generation to the result schema
"""

import structlog
from typing import Dict, Any
from motet import motet
from motet.core.commands.builtin.conversation_analysis.classifier import history_block, run_classifier
from motet.core.workers.observers import EventPriority
from motet.core.commands.builtin.conversation_analysis.data_classes import (
    ContextAnalysisData,
    ContextAnalysisResult,
)

logger = structlog.get_logger(__name__)


@motet.command(
    description="Analyze which prior conversation context and dependencies matter for answering the current user request.",
    timeout_seconds=30, priority=EventPriority.NORMAL)
def context_analysis(
    data: ContextAnalysisData) -> Dict[str, Any]:
    """
    Analyze context dependencies using LLM.
    
    Focused analysis of:
    - Clarification needs
    - References to previous conversation
    - Missing information
    - Resolved pronoun references
    
    Args:
        data: ContextAnalysisData with user text and context
        
    Returns:
        Context analysis result
    """
    return run_classifier(
        "context_analysis",
        data,
        system="You are an expert at analyzing context dependencies and resolving references. Provide analysis in exact JSON format.",
        build_prompt=lambda: _build_context_prompt(data.user_text, data.conversation_context),
        result_model=ContextAnalysisResult,
        max_tokens=400,
        fallback=lambda: _create_context_fallback(data.user_text, data.conversation_context),
        success_fields=lambda r: {"needs_clarification": r.get("needs_clarification"), "references_previous": r.get("references_previous")},
    )


def _build_context_prompt(text: str, conversation_context) -> str:
    """Build context-specific analysis prompt"""
    
    context_str = history_block(conversation_context)
    
    return f"""Analyze the context dependencies of this message: "{text}"{context_str}

Provide analysis in this exact JSON format:
{{
  "needs_clarification": true|false,
  "references_previous": true|false,
  "missing_info": ["item1", "item2"],
  "resolved_references": {{"this": "specific reference", "that": "another reference"}}
}}

Guidelines:
- needs_clarification: Whether the request is ambiguous or needs more information
- references_previous: Whether it references earlier conversation (pronouns, "that", "it", etc.)
- missing_info: List of information needed to fully address the request
- resolved_references: Map pronouns/references to what they refer to from context

Analyze both explicit and implicit references."""


def _create_context_fallback(text: str, conversation_context) -> Dict[str, Any]:
    """Create fallback context analysis using heuristics"""
    text_lower = text.lower().strip()
    word_count = len(text.split())
    
    # Check for reference indicators
    references_previous = any(word in text_lower for word in [
        "that", "this", "it", "them", "those", "these",
        "again", "also", "too", "same", "previous", "earlier"
    ])
    
    # Check for clarification needs
    needs_clarification = any(phrase in text_lower for phrase in [
        "what do you mean", "unclear", "don't understand",
        "explain", "clarify", "confused", "elaborate"
    ])
    
    # Check for vague terms that might need more info
    has_context = conversation_context and len(conversation_context) > 0
    missing_info = []
    
    if "?" in text and word_count < 5:
        needs_clarification = True
    
    if any(word in text_lower for word in ["who", "what", "where", "when", "why", "how"]) and not has_context:
        missing_info.append("More context needed for question")
    
    resolved_references = {}
    if references_previous and has_context:
        # Try to find what "that" or "it" might refer to
        if "that" in text_lower or "it" in text_lower:
            # Get last substantive message
            for msg in reversed(conversation_context):
                if msg.role == "assistant" and len(msg.content) > 20:
                    resolved_references["that"] = msg.content[:100] + "..."
                    break
    
    return {
        "needs_clarification": needs_clarification,
        "references_previous": references_previous,
        "missing_info": missing_info,
        "resolved_references": resolved_references,
        "fallback": True
    }

