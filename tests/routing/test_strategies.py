"""
Tests for Routing Strategies

Tests the least_loaded, fastest_response and specific_worker routing
strategies (seat_spread: tests/unit/workers/test_seat_spread_routing.py).
"""

import pytest

from motet.core.workers.routing.strategies.base import RoutingContext, RoutingPriority
from motet.core.workers.routing.strategies.load_based import LeastLoadedStrategy
from motet.core.workers.routing.strategies.performance import FastestResponseStrategy
from motet.core.workers.routing.strategies.specific import SpecificWorkerStrategy


@pytest.fixture
def sample_workers():
    """Sample workers for testing"""
    return [
        {
            'worker_id': 'worker-1',
            'state': 'READY',
            'current_load': 0.2,
            'serves': ['core', 'mcp'], 'implements': ['core', 'mcp', 'runtime'],
            'active_commands': 1,
            'max_concurrency': 5,
            'region': 'us-east-1',
            'cost_per_hour': 1.0
        },
        {
            'worker_id': 'worker-2',
            'state': 'READY',
            'current_load': 0.6,
            'serves': ['core', 'mcp'], 'implements': ['core', 'mcp', 'runtime'],
            'active_commands': 3,
            'max_concurrency': 5,
            'region': 'us-west-1',
            'cost_per_hour': 1.5
        },
        {
            'worker_id': 'worker-3',
            'state': 'READY',
            'current_load': 0.1,
            'serves': ['core', 'mcp', 'core.media'], 'implements': ['core', 'core.media', 'mcp', 'runtime'],
            'active_commands': 0,
            'max_concurrency': 3,
            'region': 'eu-west-1',
            'cost_per_hour': 2.0
        }
    ]


@pytest.fixture
def basic_context():
    """Basic routing context for testing"""
    return RoutingContext(
        command_type="TestCommand",
        component="core",
        priority=RoutingPriority.NORMAL,
        timeout_seconds=60
    )


class TestLoadBasedStrategies:
    """Test load-based routing strategies"""
    
    def test_least_loaded_strategy(self, sample_workers, basic_context):
        """Test least loaded strategy"""
        strategy = LeastLoadedStrategy()
        
        selected = strategy.select_worker(sample_workers, basic_context)
        
        assert selected is not None
        # worker-3 has lowest load (0.1)
        assert selected['worker_id'] == 'worker-3'
        assert 'Least loaded' in selected['selection_reason']
    
class TestPerformanceStrategies:
    """Test performance-based routing strategies"""
    
    def test_fastest_response_estimates_from_load(self, sample_workers, basic_context):
        """The lowest current_load gives the lowest estimated response time."""
        strategy = FastestResponseStrategy()

        selected = strategy.select_worker(sample_workers, basic_context)

        assert selected is not None
        assert selected['worker_id'] == min(sample_workers, key=lambda w: w['current_load'])['worker_id']
        assert selected['selection_reason'].startswith('Fastest response (estimated')
    
class TestSpecificWorkerStrategies:
    """Test specific worker routing strategies"""
    
    def test_specific_worker_success(self, sample_workers, basic_context):
        """Test specific worker strategy success"""
        strategy = SpecificWorkerStrategy('worker-2')
        
        selected = strategy.select_worker(sample_workers, basic_context)
        
        assert selected is not None
        assert selected['worker_id'] == 'worker-2'
        assert 'Specific worker requested: worker-2' in selected['selection_reason']
        assert selected['specific_worker_match'] is True
    
    def test_specific_worker_not_found(self, sample_workers, basic_context):
        """Test specific worker strategy when worker not found"""
        strategy = SpecificWorkerStrategy('nonexistent-worker')
        
        selected = strategy.select_worker(sample_workers, basic_context)
        
        assert selected is None  # No fallback configured
    
    def test_specific_worker_with_fallback(self, sample_workers, basic_context):
        """Test specific worker strategy with fallback"""
        fallback_strategy = LeastLoadedStrategy()
        strategy = SpecificWorkerStrategy(
            'nonexistent-worker',
            allow_fallback=True,
            fallback_strategy=fallback_strategy
        )
        
        selected = strategy.select_worker(sample_workers, basic_context)
        
        assert selected is not None
        assert selected['specific_worker_fallback'] is True
        assert selected['original_target'] == 'nonexistent-worker'
    
class TestStrategyScoring:
    """Test strategy scoring mechanisms"""
    
    def test_least_loaded_scoring(self, sample_workers, basic_context):
        """Test least loaded strategy scoring"""
        strategy = LeastLoadedStrategy()
        
        scores = strategy.score_workers(sample_workers, basic_context)
        
        assert len(scores) == 3
        # Scores should be inversely related to load
        worker_scores = {score.worker_id: score.score for score in scores}
        
        # worker-3 (load 0.1) should have highest score
        # worker-2 (load 0.6) should have lowest score
        assert worker_scores['worker-3'] > worker_scores['worker-1']
        assert worker_scores['worker-1'] > worker_scores['worker-2']
    
    def test_strategy_metadata(self, sample_workers, basic_context):
        """Test strategy metadata"""
        strategy = LeastLoadedStrategy()
        
        metadata = strategy.get_strategy_metadata()
        
        assert 'name' in metadata
        assert 'type' in metadata
        assert metadata['name'] == 'Least Loaded'
        assert metadata['type'] == 'LeastLoadedStrategy'


class TestComponentFiltering:
    """Strategies choose among the workers that serve the command's component"""
    
    def test_component_requirements(self, sample_workers, basic_context):
        """Only a worker that serves the component is a candidate"""
        basic_context.component = 'core.media'
        strategy = LeastLoadedStrategy()
        
        # First filter workers by the component they serve
        serving_workers = [w for w in sample_workers if basic_context.component in w.get('serves', [])]
        
        selected = strategy.select_worker(serving_workers, basic_context)
        
        assert selected is not None
        assert selected['worker_id'] == 'worker-3'  # Only worker that serves core.media
    
    def test_no_serving_workers(self, sample_workers, basic_context):
        """Test when no worker serves the component"""
        basic_context.component = 'bundle:shop'
        strategy = LeastLoadedStrategy()
        
        # Filter workers (should result in empty list)
        serving_workers = [w for w in sample_workers if basic_context.component in w.get('serves', [])]
        
        selected = strategy.select_worker(serving_workers, basic_context)
        
        assert selected is None  # No worker serves it


class TestStrategyEdgeCases:
    """Test edge cases and error conditions"""
    
    def test_empty_worker_list(self, basic_context):
        """Test strategies with empty worker list"""
        strategy = LeastLoadedStrategy()
        
        selected = strategy.select_worker([], basic_context)
        
        assert selected is None
    
    def test_single_worker(self, basic_context):
        """Test strategies with single worker"""
        single_worker = [{
            'worker_id': 'only-worker',
            'state': 'READY',
            'current_load': 0.5,
            'serves': ['core', 'mcp'], 'implements': ['core', 'mcp', 'runtime']
        }]
        
        strategy = LeastLoadedStrategy()
        selected = strategy.select_worker(single_worker, basic_context)
        
        assert selected is not None
        assert selected['worker_id'] == 'only-worker'
    
    def test_all_workers_overloaded(self, basic_context):
        """Test strategies when all workers are overloaded"""
        overloaded_workers = [
            {
                'worker_id': f'worker-{i}',
                'state': 'READY',
                'current_load': 1.0,  # 100% load
                'serves': ['core', 'mcp'], 'implements': ['core', 'mcp', 'runtime']
            }
            for i in range(3)
        ]
        
        strategy = LeastLoadedStrategy()
        selected = strategy.select_worker(overloaded_workers, basic_context)
        
        # Should still select one (least loaded among overloaded)
        assert selected is not None


class TestStrategyIntegration:
    """Test strategy integration and composition"""
    
    def test_strategy_supports_context(self, basic_context):
        """Test strategy context support"""
        strategy = SpecificWorkerStrategy('test-worker')
        
        # Should support contexts with specific worker requirements
        basic_context.require_specific_worker = True
        assert strategy.supports_context(basic_context) is True
        
        # Should not support contexts without specific worker requirements
        basic_context.require_specific_worker = False
        basic_context.target_worker_id = None
        assert strategy.supports_context(basic_context) is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
