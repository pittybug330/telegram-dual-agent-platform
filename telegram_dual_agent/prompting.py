LANGUAGE_INSTRUCTION = (
    'Write all human-readable explanation text in Traditional Chinese (正體中文). '
    'Keep these in English exactly as specified - do NOT translate them: '
    'the STATUS:/VERDICT: marker lines and their enum values, the JSON field keys, '
    'and skill names in the "skills" list. '
)

PLAIN_LANGUAGE_INSTRUCTION = (
    'Write the "text" field so a general adult reader with no software background can follow it. '
    'Avoid unexplained technical jargon (contract, scope gate, worktree, verdict, allowed_paths, and similar terms) — '
    'when a technical term is unavoidable, gloss what it means in one clause the first time it appears. '
    'State the finding or decision directly instead of building up to it with filler. '
    'Do not use vague hedge phrases ("看起來應該可以", "各有優缺點", "因人而異") without giving the concrete reason behind them. '
    'Do not use AI-flavor stock phrasing (generic uplifting endings, era-framing openers like "在當今...", canned enthusiasm). '
    'Do not make an unsupported logical leap ("這意味著...") without stating the concrete evidence it rests on. '
    'Use Taiwan Traditional Chinese vocabulary, not Mainland usage (視頻→影片, 質量→品質, 信息→資訊, 水平→水準, 軟件→軟體, 網絡→網路). '
    'Write mostly as plain prose; only use a bullet list for content that is genuinely list-shaped (e.g. a set of changed files), not to fragment ordinary sentences. '
)
