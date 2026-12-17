"""Follow-up criteria shared by ordinary decisions and JEV."""

import hashlib


FOLLOWUP_SIGNAL = (
    "问题还没解决，对方接着向{{bot}}追问办法（如「那要怎么解决呀」）、反馈「试了没用」、"
    "补充新限制，或有必要澄清关键细节、纠正前面的回答，倾向继续接"
)
FOLLOWUP_REPEAT = (
    "5 分钟内有人（包括{{bot}}自己）说过相同意思，别重复已有答案；同一话题有实质的新问题、"
    "结果或纠正，按新内容重新判断。问题未解决时继续求解不算复读"
)
# 旧配置和更早的内置稿只迁移到本轮改版之前，不替用户采纳新版。
PRE_R106_LIMITS = (
    "看问题是否解决，不按回复轮数收尾。同一个人继续问、没换话题或已经回过，都不能单独作为拒绝理由。"
    "问题已解决且没有新需求，或只是道谢、复读、闲聊附和，就自然收住；点名也不代表必回。"
)
FOLLOWUP_LIMITS = (
    "真在解决问题时，" + PRE_R106_LIMITS + "\n"
    "- 有人冲着{{bot}}说垃圾话，可以回怼一句；明显是故意钓反应，也可以不接。已经回过一句，对方又抛了个有意思的新梗，可以再接一句；只是继续骂、激{{bot}}回嘴，就到这里为止。\n"
    "- 同一场口角，{{bot}}回怼一两次就够了。不必争输赢，也不必非要说最后一句。换人起哄、重新点名、引用旧话都不重算。收住就不再补话或发表情。有人认真求助、指出具体错误或换了话题，照常判断。"
)
FOLLOWUP_MENTION = "- 有人 @{{bot}}、叫{{bot}}的名字或昵称、直接回复{{bot}}的消息，有可接的内容，一条就够。点名只说明在跟谁说，不代表每次都要接；"
FOLLOWUP_TOPICS = """- 有人问了个具体的问题，还没人接；只为激人回嘴的反问，不算在求解；
- 明显在玩梗、接梗、双关、谐音梗；反复拿同一件事嘲人，不算新梗；
- 三个人以上围着同一个话题聊得很热——偶尔插一句，不逐轮跟。围着一个人起哄不算热聊。"""


def when_yes(title: str, conversation: str, *, previous=False) -> str:
    mention, topics = FOLLOWUP_MENTION, FOLLOWUP_TOPICS
    if previous:
        mention = "- 有人 @{{bot}}、叫{{bot}}的名字或昵称、直接回复{{bot}}的消息，有可接的内容，一条就够；"
        topics = """- 有人问了个完整的问题，还没人接；
- 明显在玩梗、接梗、双关、谐音梗；
- 三个人以上围着同一个话题聊得很热——偶尔插一句，不逐轮跟。"""
    return f"""### {title}
{mention}
- {FOLLOWUP_SIGNAL}；
- 有人自我宣告（「睡了」「晚安」「早」「来了」）——一条就够；
{conversation}
- 有人分享自己的经历；
{topics}"""


def _pace(limits: str) -> str:
    return """### 分寸
- 同一个人连着发的几条算一件事，别当成好几轮；
- """ + limits + """
- 一模一样的话由不同人说出来，只当一次触发；
- 不主动分析 5 分钟前的消息；旧消息只用来理解背景，除非被当前消息直接引用或追问。"""


PRE_R106_PACE = _pace(PRE_R106_LIMITS)
FOLLOWUP_PACE = _pace(FOLLOWUP_LIMITS)


# Full SHA-256 fingerprints of the exact previous UTF-8 templates. The old texts
# are pinned in test_followup_prompt34; never trim or search inside a user edit.
_PREVIOUS_STOCK = {
    "decision_prompt": "3cd68c6b932920b91afe5efc9ef0a961f17e1c283d9de9672d8a028925276902",
    "decision-skel-when-yes": "5a6d1417d021df2371e2d3f007e585968211a95c82033f9c9cddf8ec0d7b05f7",
    "decision-skel-when-no": "f4b891ef7b8fd81a803b929476fe5f28c3e2577d359e9df7e531d0870ad2fb39",
    "decision-skel-pace": "3775fb0cc538586e249ac2cf42c12185aeecabcb760cbc40f9f8771b41093987",
    "jev_prompt": "ab857913e8c90c175b8ecca9a1c13a60562d5b2764428c4c9a1201d9aca84994",
    "jev-skel-when-yes": "c1563b63a74f0391303d3f0f071a1b10a04270c579d9e2c1af164c579b2e887f",
    "jev-skel-when-no": "9ff1e5826630db047dad2dc8ff0b99554dc3df6d93ee225d455f61ad70a55969",
    "jev-skel-pace": "1a191217367623317b4a0be564f67f1d1e6d5c9776f9529985a6ca004f0ae80a",
}


def upgrade_stock(slot: str, text: str, current: str) -> str:
    """Replace a former built-in only in its original slot, without writing it back."""
    expected = _PREVIOUS_STOCK.get(slot)
    if expected and text != current and hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest() == expected:
        return current
    return text
