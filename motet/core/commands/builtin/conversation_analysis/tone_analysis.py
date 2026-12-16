"""
Motet - Tone Analysis Command

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-12

Description:
    Tone and emotional state analysis command using LLM.
    Identifies emotional tone, urgency, satisfaction, and communication style.

Dependencies:
    - structlog: Structured logging
    - typing: Type hints
    - Decorator command system

Usage:
    from motet.core.commands.builtin.conversation_analysis.tone_analysis import tone_analysis
    
    command = tone_analysis(
        task_id="task-123",
        conversation_id="conv-456",
        data=ToneAnalysisData(
            user_text="I'm frustrated with this issue",
            analysis_model="gpt-4o-mini"
        )
    )
    result = motet.do(command)

Notes:
    - Analyzes emotional state and communication style
    - Uses LLM for nuanced tone understanding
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
    ToneAnalysisData,
    ToneAnalysisResult,
)

logger = structlog.get_logger(__name__)


@motet.command(
    description="Detect user tone and emotional state from the message to adapt reply style and urgency.",
    timeout_seconds=30, priority=EventPriority.NORMAL)
def tone_analysis(
    data: ToneAnalysisData) -> Dict[str, Any]:
    """
    Analyze user tone and emotional state using LLM.
    
    Focused analysis of:
    - Emotional state (frustrated, excited, confused, etc.)
    - Urgency level
    - Satisfaction level
    - Communication style
    
    Args:
        data: ToneAnalysisData with user text and context
        
    Returns:
        Tone analysis result with emotion, urgency, satisfaction, style, confidence
    """
    return run_classifier(
        "tone_analysis",
        data,
        system="You are an expert at analyzing emotional tone and communication style. Provide analysis in exact JSON format.",
        build_prompt=lambda: _build_tone_prompt(data.user_text, data.conversation_context),
        result_model=ToneAnalysisResult,
        max_tokens=300,
        fallback=lambda: _create_tone_fallback(data.user_text),
        success_fields=lambda r: {"emotion": r.get("emotion"), "urgency": r.get("urgency")},
    )


def _build_tone_prompt(text: str, conversation_context) -> str:
    """Build tone-specific analysis prompt"""
    
    context_str = history_block(conversation_context)
    
    return f"""Analyze the tone and emotional state of this message: "{text}"{context_str}

Provide analysis in this exact JSON format:
{{
  "emotion": "frustrated|excited|confused|confident|neutral|anxious|satisfied",
  "urgency": "low|medium|high",
  "satisfaction": "low|medium|high",
  "communication_style": "direct|collaborative|exploratory|structured",
  "confidence": 0.0-1.0
}}

Guidelines:
- emotion: Primary emotional state expressed
- urgency: How urgent or time-sensitive the request is
- satisfaction: User's satisfaction level with interaction
- communication_style: How the user prefers to communicate
- confidence: Your confidence in this assessment

Consider conversation history for emotional progression."""


def _create_tone_fallback(text: str) -> Dict[str, Any]:
    """Create fallback tone analysis using heuristics"""
    text_lower = text.lower().strip()
    
    emotion = "neutral"
    urgency = "medium"
    satisfaction = "medium"
    style = "direct"
    
    # Simple heuristics
    if any(word in text_lower for word in ["urgent", "asap", "immediately", "now", "quickly"]):
        urgency = "high"
    if any(word in text_lower for word in ["frustrated", "annoyed", "angry", "disappointed"]):
        emotion = "frustrated"
        satisfaction = "low"
    elif any(word in text_lower for word in ["excited", "great", "amazing", "wonderful"]):
        emotion = "excited"
        satisfaction = "high"
    elif any(word in text_lower for word in ["confused", "unclear", "don't understand"]):
        emotion = "confused"
    
    if "?" in text and text.count("?") > 1:
        style = "exploratory"
    
    return {
        "emotion": emotion,
        "urgency": urgency,
        "satisfaction": satisfaction,
        "communication_style": style,
        "confidence": 0.3,  # Low confidence for fallback
        "fallback": True
    }

