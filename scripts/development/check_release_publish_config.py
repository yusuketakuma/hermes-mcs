#!/usr/bin/env python3
"""release-publishに必要な外部設定を公開開始前に検査する。"""
import os
import sys

HEX = frozenset('0123456789abcdef')
API_BASE_VAR = 'MCS_PUBLISH_API_BASE'
HASH_VARS = (
    'MCS_RELEASE_POLICY_SHA256',
    'MCS_VERIFIER_CLOSURE_SHA256',
    'MCS_PUBLISH_TOOLCHAIN_SHA256',
)
REQUIRED_VARS = (API_BASE_VAR, *HASH_VARS)


def _is_sha256(value):
    return isinstance(value, str) and len(value) == 64 \
        and all(c in HEX for c in value)


def problems(env=None):
    """不足している公開設定の説明を返す。値そのものは出力に含めない。"""
    env = os.environ if env is None else env
    out = []
    base = env.get(API_BASE_VAR, '')
    if not isinstance(base, str) or not base.startswith('https://'):
        out.append(API_BASE_VAR + 'が未設定かhttps URLではありません。'
                   '中央APIのhttps URLをGitHub Actions variableまたはsecretへ設定してください。')
    for name in HASH_VARS:
        if not _is_sha256(env.get(name, '')):
            out.append(name + 'が未設定か64桁の小文字hexではありません。'
                       '承認済みの値をGitHub Actions variableまたはsecretへ設定してください。')
    return out


def main():
    bad = problems()
    for message in bad:
        print('::error::' + message)
    if bad:
        print('::error::release-publishを開始しません。公開用environment `mcs-release-publish` '
              'またはrepositoryのActions設定を確認してください。')
        return 1
    print('release-publish config: ok')
    return 0


if __name__ == '__main__':
    sys.exit(main())
