"""Models and prices from models.json."""
import json
import os
from pathlib import Path

CONFIG_PATH = Path(os.getenv('MODELS_CONFIG') or Path(__file__).resolve().parent / 'models.json')


def load():
    """Read the file each time, so price edits apply without a restart."""
    with open(CONFIG_PATH, encoding='utf-8') as handle:
        return json.load(handle)


def _rates(model):
    for entry in load()['models']:
        if entry['id'] == model:
            rates = (entry.get('batch_input_usd_per_mtok'), entry.get('batch_output_usd_per_mtok'))
            return None if None in rates or '' in rates else (float(rates[0]), float(rates[1]))
    return None


def has_price(model):
    return _rates(model) is not None


def cost(model, input_tokens, output_tokens):
    rates = _rates(model)
    if rates is None:
        return None
    return (input_tokens * rates[0] + output_tokens * rates[1]) / 1e6


def order_models(api_ids):
    """The API's list if there is one, else the configured list; default first."""
    config = load()
    ids = list(api_ids) or [entry['id'] for entry in config['models']]
    default = config.get('default_model')
    if default in ids:
        ids.remove(default)
        ids.insert(0, default)
    return ids
