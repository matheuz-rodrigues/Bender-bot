import discord
from discord.ext import commands

intents = discord.Intents.default()
intents.message_content = True
intents.members = True  # on_member_join (welcome.py)
bot = commands.Bot(
    command_prefix='.',
    intents=intents,
    # Limite de RAM da Discloud: nada usa o cache de mensagens (os botões persistentes recebem a
    # mensagem na própria interação) e a lista completa de membros não é necessária.
    max_messages=100,
    chunk_guilds_at_startup=False,
)
