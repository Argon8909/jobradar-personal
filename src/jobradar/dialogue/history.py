"""Conservative history-only token budget, without a vendor tokenizer dependency."""
import json

DEFAULT_HISTORY_TOKENS=4096


def token_upper_estimate(message):
    # UTF-8 bytes conservatively bound byte/subword content; framing is estimated.
    # This is not a claim to exactly count DeepSeek's proprietary prompt tokens.
    return len(json.dumps(message,ensure_ascii=False,separators=(',',':')).encode('utf-8'))+8


def select_turns(messages,budget):
    turns=[];pending=None
    for message in messages:
        if message['role']=='user':pending=message
        elif pending is not None and message['role']=='assistant':
            turns.append([pending,message]);pending=None
    selected=[];cost=0
    for turn in reversed(turns):
        size=sum(token_upper_estimate(message) for message in turn)
        if cost+size>budget:break  # Do not pull old conditions around an omitted newer turn.
        selected[:0]=turn;cost+=size
    return selected
