import os
from unittest import TestCase
from unittest.mock import patch

from infraops.agents import AgentDecision, Team


class AgentTests(TestCase):
    def test_review_rounds_use_structured_feedback(self):
        calls = []

        def reason(agent):
            calls.append(agent)
            if agent.role == 'infrastructure':
                if agent.round:
                    self.assertIn('Reduce estimated cost', [review['summary'] for review in agent.reviews])
                return AgentDecision(summary='Allocated an eligible SKU', preferences={'web': 'cheap' if agent.round else 'large'}), 10
            if agent.role == 'finops' and not agent.round:
                return AgentDecision(summary='Reduce estimated cost', verdict='revise'), 10
            return AgentDecision(summary='Review complete'), 10

        with patch.dict(os.environ, {'INFRA_MAX_AGENT_REVISIONS': '1', 'INFRA_MAX_AGENT_STEPS': '20'}):
            result = Team(reason=reason).run('infrastructure', 'Plan web', {'eligible': {
                'web': [{'name': 'cheap'}, {'name': 'large'}]}}, preview=lambda choices: choices)
        self.assertEqual(result.revisions, 1)
        self.assertEqual(result.allocation, {'web': 'cheap'})
        self.assertEqual(result.status, 'reviewed')
        self.assertEqual(len(calls), 10)

    def test_rejects_fabricated_citations_and_execution_fields(self):
        def reason(agent):
            output = {'summary': 'Unsafe input'}
            if agent.role == 'devops':
                output['citations'] = ['missing']
            else:
                output['approved'] = True
            return output, None

        result = Team(reason=reason).run('devops', 'Review CI', {})
        self.assertEqual([item.status for item in result.trace], ['unavailable', 'rejected', 'unavailable'])
        self.assertEqual(result.status, 'incomplete')

    def test_step_limit_is_enforced(self):
        with patch.dict(os.environ, {'INFRA_MAX_AGENT_STEPS': '2'}):
            result = Team(reason=lambda _: (AgentDecision(summary='Revise', verdict='revise'), None)).run(
                'infrastructure', 'Review CI', {})
        self.assertEqual(len(result.trace), 2)
        self.assertEqual(result.revisions, 0)

    def test_planning_observations_are_reported_as_findings(self):
        notes = ['Static validation passed', 'Mock pricing estimate: USD 36.50 per month']

        def reason(_):
            return AgentDecision(summary='Reviewed', findings=[notes[0]], confirmed=notes), None

        result = Team(reason=reason).run('infrastructure', 'Allocate one VM', {})
        validation = next(item.decision for item in result.trace if item.role == 'validation')
        self.assertEqual(validation.findings, notes)
        self.assertEqual(validation.confirmed, [])
