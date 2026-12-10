"""Posts the ad hoc messages through integrations.slack (same channel as onboarding). Never raises. The worker takes
any object with these methods, so tests pass a fake and scan what it was handed."""

from integrations import slack
from integrations.deal_owner import with_owner

from . import approval


class SlackNotifier:
    def gate(self, text: str, job_id: str, plan_hash: str, nonce: str, deal_id=None) -> str | None:
        return slack.post_adhoc_gate(with_owner(text, deal_id), approval.button_value(job_id, plan_hash, nonce))

    def match(self, text: str, job_id: str, plan_hash: str, nonce: str, choices=None, deal_id=None) -> str | None:
        """`choices` (several Famly children): [(Famly id, name)] -> one "That's <name>" button each."""
        def label(child_id, name):                      # Slack caps a button at 75 characters: cut the name, never the id
            room = 75 - len(f"That's  ({child_id})")
            name = name or "name not available"
            return f"That's {name if len(name) <= room else name[:max(room - 1, 1)] + '…'} ({child_id})"
        buttons = [(label(child_id, name),
                    approval.button_value(job_id, plan_hash, nonce, child_id)) for child_id, name in choices or []]
        return slack.post_adhoc_match(with_owner(text, deal_id), approval.button_value(job_id, plan_hash, nonce), buttons or None)

    def hold(self, text: str, job_id: str, nonce: str, deal_id=None) -> str | None:
        return slack.post_adhoc_hold(with_owner(text, deal_id), approval.button_value(job_id, "", nonce))

    def notice(self, text: str, deal_id=None) -> bool:
        return slack.post_notice(with_owner(text, deal_id))
