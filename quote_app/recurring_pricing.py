"""Recurring price range helpers.

The recurring price is the normal package price recalculated with a few of the
customer's answers replaced by fixed "recurring" answers (configured per service
in ServiceSettings.recurring_answer_overrides). The replacements live only in
memory: nothing here writes to the database or changes the quoted price.
"""
from service_app.models import QuestionOption, OptionPricing


class _OptionResponseList:
    """Mimics a related manager: only `.all()` is used by the pricing code."""

    def __init__(self, items):
        self._items = items

    def all(self):
        return list(self._items)


class _OverrideOptionResponse:
    def __init__(self, option):
        self.option = option
        self.option_id = option.id
        self.quantity = 1


class RecurringQuestionResponse:
    """Stand-in for a CustomerQuestionResponse with its answer replaced. Never saved."""

    def __init__(self, original, yes_no_answer=None, option=None):
        self._original = original
        self.yes_no_answer = original.yes_no_answer if yes_no_answer is None else yes_no_answer
        if option is not None:
            self.option_responses = _OptionResponseList([_OverrideOptionResponse(option)])

    def __getattr__(self, name):
        # Everything not replaced (question, sub_question_responses, measurement_responses, ...)
        return getattr(self._original, name)


def get_recurring_settings(service):
    """Service settings if the recurring price range is enabled, else None."""
    settings = getattr(service, 'settings', None)
    if settings is None or not settings.show_recurring_price_range:
        return None
    return settings


def load_override_options(overrides, packages, all_option_pricings):
    """Fetch override options and add their pricing rules to all_option_pricings (in place)."""
    option_ids = [
        ov['option_id'] for ov in overrides.values()
        if isinstance(ov, dict) and ov.get('option_id')
    ]
    if not option_ids:
        return {}
    options = {str(o.id): o for o in QuestionOption.objects.filter(id__in=option_ids)}
    for op in OptionPricing.objects.filter(option_id__in=list(options.keys()), package__in=packages):
        all_option_pricings[(op.option_id, op.package_id)] = op
    return options


def _condition_met(question, parent_response):
    parent_type = parent_response.question.question_type
    if parent_type in ('yes_no', 'conditional'):
        actual = 'yes' if parent_response.yes_no_answer else 'no'
        return (question.condition_answer or '').lower() == actual
    if parent_type in ('describe', 'quantity'):
        if not question.condition_option_id:
            return True
        selected = {opt.option_id for opt in parent_response.option_responses.all()}
        return question.condition_option_id in selected
    return True


def build_recurring_question_responses(question_responses, overrides, override_options):
    """Customer's responses with the recurring overrides applied.

    - yes/no & conditional questions: answer replaced with the override Yes/No.
    - describe questions: selection replaced with the override option.
    - Child (conditional) answers are dropped when an overridden parent no longer
      triggers them (e.g. walls washed forced to "No" drops its follow-up questions).
    - Questions the customer never answered are left out, as in the normal price.
    """
    question_responses = list(question_responses)
    by_question = {str(qr.question_id): qr for qr in question_responses}

    effective = {}
    replaced = set()
    for qid, qr in by_question.items():
        override = overrides.get(qid)
        qtype = qr.question.question_type
        if isinstance(override, dict):
            if qtype in ('yes_no', 'conditional') and isinstance(override.get('yes_no_answer'), bool):
                effective[qid] = RecurringQuestionResponse(qr, yes_no_answer=override['yes_no_answer'])
                replaced.add(qid)
                continue
            option = override_options.get(str(override.get('option_id')))
            if qtype == 'describe' and option is not None and option.question_id == qr.question_id:
                effective[qid] = RecurringQuestionResponse(qr, option=option)
                replaced.add(qid)
                continue
        effective[qid] = qr

    kept_cache = {}

    def is_kept(qid, depth=0):
        if qid in kept_cache:
            return kept_cache[qid]
        question = by_question[qid].question
        parent_id = str(question.parent_question_id) if question.parent_question_id else None
        if parent_id is None or parent_id not in by_question or depth > 20:
            kept = True
        elif not is_kept(parent_id, depth + 1):
            kept = False
        elif parent_id in replaced:
            kept = _condition_met(question, effective[parent_id])
        else:
            kept = True
        kept_cache[qid] = kept
        return kept

    return [effective[str(qr.question_id)] for qr in question_responses if is_kept(str(qr.question_id))]
