"""Keep the API key out of text, and keep model output from loading remote content."""
import os
import re

KEY_PATTERN = re.compile(r'sk-ant-[A-Za-z0-9_\-]+')


def redact(text):
    text = str(text)
    key = (os.getenv('ANTHROPIC_API_KEY') or '').strip()
    if key:
        text = text.replace(key, '[redacted]')
    return KEY_PATTERN.sub('[redacted]', text)


def safe_markdown(text):
    """Stop Markdown images, which the browser fetches without a click.

    Injected instructions could otherwise make the model emit an image URL that
    carries conversation data to someone else's server. A zero-width space
    breaks the syntax. Raw HTML is already escaped by st.markdown.
    """
    return (text or '').replace('![', '!\u200b[')
