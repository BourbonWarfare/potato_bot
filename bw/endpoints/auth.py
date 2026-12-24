from bw.endpoints.endpoint import Endpoint


class Attempt(Endpoint):
    endpoint = 'attempt'


class Discord(Endpoint):
    endpoint = 'discord'
    attempt = Attempt()


class Bot(Endpoint):
    endpoint = 'bot'


class Login(Endpoint):
    endpoint = 'login'
    discord = Discord()
    bot = Bot()


class Auth(Endpoint):
    endpoint = 'auth'
    login = Login()
