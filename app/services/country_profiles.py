"""Public VLESS country profiles. Upstream SOCKS credentials never leave the server."""
from urllib.parse import quote, urlencode

COUNTRIES = [('jp', '🇯🇵 Япония'), ('nl', '🇳🇱 Нидерланды'), ('fr', '🇫🇷 Франция'),
             ('de', '🇩🇪 Германия'), ('us', '🇺🇸 США'), ('ca', '🇨🇦 Канада')]


def make_country_profiles(user_uuid: str, entry_host: str, countries=COUNTRIES) -> list[str]:
    profiles = []
    for country, name in countries:
        params = urlencode({'encryption': 'none', 'security': 'tls', 'type': 'xhttp',
                            'mode': 'packet-up', 'fp': 'qq', 'sni': 'pay.neurosmmai.ru',
                            'host': 'pay.neurosmmai.ru', 'path': '/connect-'+country+'/', 'alpn': 'h2'})
        profiles.append(f'vless://{user_uuid}@{entry_host}:443?{params}#{quote(name)}')
    return profiles
