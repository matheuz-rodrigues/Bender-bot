"""Liga/desliga a máquina de desenvolvimento (EC2 proapp-dev).

Comandos: .ligar, .desligar, .status (apelido .maquina), .tarefas e /ligar, /desligar, /status, /codigo, /tarefas.

/tarefas liga a máquina e pede a sessão "Tarefas Linear" do Claude (serviço proapp-tarefas na EC2),
que pega os cards do cycle atual e conversa pelo app do Claude.

Se o login do Claude venceu, a EC2 (serviço proapp-claude-login) publica o link de login no
Parameter Store; o Bender manda o link em particular e devolve o código com /codigo.

Só o criador pode usar. A credencial AWS (usuário IAM bender-ec2) só consegue ligar,
desligar e consultar essa instância, ler o status do login e gravar o código. Chamadas à API da AWS assinadas na mão (SigV4),
sem boto3, para não pesar na RAM da Discloud.
"""

import asyncio
import datetime
import hashlib
import hmac
import json
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET

import discord
import requests
from discord import app_commands

from bot_instance import bot
from settings import AWS_EC2_KEY_ID, AWS_EC2_SECRET, AWS_EC2_REGION, AWS_EC2_INSTANCE

CRIADOR_ID = 796471574827237436
ESTADOS = {
    "pending": "🟡 ligando",
    "running": "🟢 ligada",
    "stopping": "🟠 desligando",
    "stopped": "⚫ desligada",
    "shutting-down": "🔴 sendo destruída",
    "terminated": "🔴 destruída",
}


def _h(chave, msg):
    return hmac.new(chave, msg.encode(), hashlib.sha256).digest()


def _chamar_ec2(acao, **params):
    """Chama a API Query do EC2 com assinatura SigV4 e devolve o XML da resposta."""
    host = f"ec2.{AWS_EC2_REGION}.amazonaws.com"
    params = {"Action": acao, "Version": "2016-11-15", **params}
    agora = datetime.datetime.now(datetime.timezone.utc)
    amz_date = agora.strftime("%Y%m%dT%H%M%SZ")
    dia = agora.strftime("%Y%m%d")

    q = lambda s: urllib.parse.quote(str(s), safe="-_.~")
    query = "&".join(f"{q(k)}={q(v)}" for k, v in sorted(params.items()))
    cabecalhos = f"host:{host}\nx-amz-date:{amz_date}\n"
    assinados = "host;x-amz-date"
    requisicao = "\n".join(["GET", "/", query, cabecalhos, assinados, hashlib.sha256(b"").hexdigest()])
    escopo = f"{dia}/{AWS_EC2_REGION}/ec2/aws4_request"
    a_assinar = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, escopo, hashlib.sha256(requisicao.encode()).hexdigest()]
    )
    chave = _h(_h(_h(_h(f"AWS4{AWS_EC2_SECRET}".encode(), dia), AWS_EC2_REGION), "ec2"), "aws4_request")
    assinatura = hmac.new(chave, a_assinar.encode(), hashlib.sha256).hexdigest()

    r = requests.get(
        f"https://{host}/?{query}",
        headers={
            "x-amz-date": amz_date,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={AWS_EC2_KEY_ID}/{escopo}, "
            f"SignedHeaders={assinados}, Signature={assinatura}",
        },
        timeout=20,
    )
    if r.status_code != 200:
        erro = ET.fromstring(r.text).find(".//{*}Message") if r.text.startswith("<") else None
        raise RuntimeError(erro.text if erro is not None else f"HTTP {r.status_code}")
    return ET.fromstring(r.text)


def _chamar_ssm(acao, **corpo):
    """Chama a API JSON do SSM (Parameter Store). Devolve None se o parâmetro não existe."""
    host = f"ssm.{AWS_EC2_REGION}.amazonaws.com"
    dados = json.dumps(corpo).encode()
    alvo = f"AmazonSSM.{acao}"
    agora = datetime.datetime.now(datetime.timezone.utc)
    amz_date = agora.strftime("%Y%m%dT%H%M%SZ")
    dia = agora.strftime("%Y%m%d")
    tipo = "application/x-amz-json-1.1"

    assinados = "content-type;host;x-amz-date;x-amz-target"
    cabecalhos = f"content-type:{tipo}\nhost:{host}\nx-amz-date:{amz_date}\nx-amz-target:{alvo}\n"
    requisicao = "\n".join(["POST", "/", "", cabecalhos, assinados, hashlib.sha256(dados).hexdigest()])
    escopo = f"{dia}/{AWS_EC2_REGION}/ssm/aws4_request"
    a_assinar = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, escopo, hashlib.sha256(requisicao.encode()).hexdigest()]
    )
    chave = _h(_h(_h(_h(f"AWS4{AWS_EC2_SECRET}".encode(), dia), AWS_EC2_REGION), "ssm"), "aws4_request")
    assinatura = hmac.new(chave, a_assinar.encode(), hashlib.sha256).hexdigest()

    r = requests.post(
        f"https://{host}/",
        data=dados,
        headers={
            "Content-Type": tipo,
            "x-amz-date": amz_date,
            "x-amz-target": alvo,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={AWS_EC2_KEY_ID}/{escopo}, "
            f"SignedHeaders={assinados}, Signature={assinatura}",
        },
        timeout=20,
    )
    if r.status_code != 200:
        if "ParameterNotFound" in r.text:
            return None
        raise RuntimeError(f"SSM HTTP {r.status_code}: {r.text[:200]}")
    return r.json()


# Contas vigiadas na EC2 (mesmos nomes do CONTAS em /usr/local/bin/proapp-claude-login).
# A conta 1 está desativada por enquanto; para religar, inclua "conta1": "conta 1" aqui e lá.
CONTAS_CLAUDE = {"conta2": "conta 2 (Proapp)"}
PREFIXO_LOGIN = "/proapp-dev/claude-login"


def _status_login(conta):
    """Último status publicado pela EC2: {"estado": "conectado"|"link"|"erro", "em": epoch, ...} ou None."""
    r = _chamar_ssm("GetParameter", Name=f"{PREFIXO_LOGIN}/{conta}/status")
    return json.loads(r["Parameter"]["Value"]) if r else None


def _gravar_codigo(conta, codigo):
    _chamar_ssm("PutParameter", Name=f"{PREFIXO_LOGIN}/{conta}/codigo", Value=codigo, Type="String", Overwrite=True)


def _texto_login(conta, s):
    nome = CONTAS_CLAUDE[conta]
    if s["estado"] == "conectado":
        return f"✅ Claude da {nome} logado. A sessão **proapp-dev** já deve aparecer em Code → Remote Control."
    if s["estado"] == "link":
        aviso = f"⚠️ {s['aviso']}\n" if s.get("aviso") else ""
        return (
            f"{aviso}🔑 O login do Claude da **{nome}** venceu. [Clique aqui para autorizar]({s['link']}), "
            "entre com a conta certa, copie o código e mande `/codigo`."
        )
    return f"❌ Claude da {nome}: {s.get('aviso') or 'erro desconhecido'}."


def _linha_login(conta, s, agora=None):
    """Linha do /status sobre o login. Sem o link: essa resposta aparece para o canal todo."""
    agora = agora or time.time()
    prefixo = f"🔑 Claude {CONTAS_CLAUDE[conta]}: "
    vence = (s or {}).get("vence")
    if not s:
        return prefixo + "sem informação de login"
    if s["estado"] == "link" or (vence and vence <= agora):
        return prefixo + "**login vencido**, mande `/ligar` para receber o link"
    if s["estado"] == "erro":
        return prefixo + (s.get("aviso") or "erro desconhecido")
    return prefixo + (f"logado, vence <t:{vence}:d> (<t:{vence}:R>)" if vence else "logado")


async def _linhas_login():
    async def uma(conta):
        try:
            return _linha_login(conta, await _em_thread(_status_login, conta))
        except Exception as e:  # o login não pode esconder o status da máquina
            print(f"[ec2] status do login ({conta}): {e}")
            return f"🔑 Claude {CONTAS_CLAUDE[conta]}: não consegui conferir o login"

    return "\n".join(await asyncio.gather(*(uma(conta) for conta in CONTAS_CLAUDE)))


async def _esperar_status(conta, desde, segundos):
    """Espera a EC2 publicar um status mais novo que `desde` (epoch)."""
    limite = time.monotonic() + segundos
    while time.monotonic() < limite:
        s = await _em_thread(_status_login, conta)
        if s and s["em"] >= desde:
            return s
        await asyncio.sleep(5)
    return None


async def _avisar_login(privado, desde, segundos):
    """Manda em particular a situação do login de cada conta."""
    async def uma(conta):
        try:
            s = await _esperar_status(conta, desde, segundos)
            texto = _texto_login(conta, s) if s else (
                f"❓ A máquina não informou o login do Claude da {CONTAS_CLAUDE[conta]}."
            )
        except Exception as e:
            texto = f"Não consegui conferir o login do Claude: `{e}`"
        await privado(texto)

    await asyncio.gather(*(uma(conta) for conta in CONTAS_CLAUDE))


# --- /tarefas: a EC2 (serviço proapp-tarefas) lê o pedido e abre a sessão "Tarefas Linear" ---
CONTA_TAREFAS = "conta2"


def _pedir_tarefas(em):
    _chamar_ssm("PutParameter", Name=f"{PREFIXO_LOGIN}/{CONTA_TAREFAS}/tarefas-pedido",
                Value=json.dumps({"em": em}), Type="String", Overwrite=True)


def _status_tarefas():
    r = _chamar_ssm("GetParameter", Name=f"{PREFIXO_LOGIN}/{CONTA_TAREFAS}/tarefas-status")
    return json.loads(r["Parameter"]["Value"]) if r else None


def _texto_tarefas(s):
    if s["estado"] == "iniciada":
        return "🤖 Sessão **Tarefas Linear** aberta. Abre o app do Claude (Code) que eu já tô listando teus cards."
    if s["estado"] == "ja_rodando":
        return "🤖 A sessão **Tarefas Linear** já tava aberta. Vai lá no app do Claude responder, preguiçoso."
    if s["estado"] == "esperando_login":
        return "🔑 A sessão das tarefas tá esperando o login do Claude: usa o link que eu te mandei e o `/codigo`."
    return f"❌ Tarefas: {s.get('aviso') or 'erro desconhecido'}"


async def _esperar_tarefas(privado, desde, segundos=40 * 60):
    """Repassa cada estado novo que a EC2 publicar, até a sessão abrir ou dar erro."""
    limite = time.monotonic() + segundos
    ultimo = None
    while time.monotonic() < limite:
        s = await _em_thread(_status_tarefas)
        if s and s["em"] >= desde and s["estado"] != ultimo:
            ultimo = s["estado"]
            await privado(_texto_tarefas(s))
            if ultimo != "esperando_login":
                return
        await asyncio.sleep(5)
    await privado("❓ A máquina não abriu a sessão das tarefas. Confere com `/status`.")


async def _tarefas(enviar, privado):
    inicio = int(time.time())
    try:
        await _em_thread(_pedir_tarefas, inicio)  # antes de ligar: a EC2 lê o pedido assim que sobe
    except Exception as e:
        await enviar(f"Não consegui pedir as tarefas à máquina: `{e}`")
        return
    await asyncio.gather(_ligar(enviar, privado), _esperar_tarefas(privado, inicio))


def _estado():
    xml = _chamar_ec2("DescribeInstances", **{"InstanceId.1": AWS_EC2_INSTANCE})
    return xml.find(".//{*}instanceState/{*}name").text


# Preços on-demand em sa-east-1 (tabela de preços da AWS, nov/2026).
PRECO_HORA_USD = {"m7i-flex.large": 0.15262}
PRECO_DISCO_GB_MES_USD = 0.152  # gp3
DISCO_GB = 40  # tamanho do EBS (o DescribeInstances não informa; ler exigiria ec2:DescribeVolumes)
def _usd(valor, casas=2):
    return f"US$ {valor:.{casas}f}".replace(".", ",")


REGEX_DATA_GMT = re.compile(r"\((\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) GMT\)")


def _detalhes():
    """Estado, tipo, desde quando está ligada e por que/quando desligou (dados do DescribeInstances)."""
    xml = _chamar_ec2("DescribeInstances", **{"InstanceId.1": AWS_EC2_INSTANCE})
    inst = xml.find(".//{*}instancesSet/{*}item")
    texto = lambda caminho: (inst.find(caminho).text if inst.find(caminho) is not None else "") or ""
    return {
        "estado": texto("{*}instanceState/{*}name"),
        "tipo": texto("{*}instanceType"),
        "ligada_em": texto("{*}launchTime"),
        "transicao": texto("{*}reason"),
        "motivo": texto("{*}stateReason/{*}code"),
        "disco_gb": DISCO_GB,
    }


def _texto_status(d, agora=None):
    """Monta a resposta do /status. Horários em formato do Discord (<t:...>), que aparecem no fuso de quem lê."""
    agora = agora or datetime.datetime.now(datetime.timezone.utc)
    linhas = [f"**proapp-dev**: {ESTADOS.get(d['estado'], d['estado'])}"]
    preco = PRECO_HORA_USD.get(d["tipo"])

    if d["estado"] in ("running", "pending") and d["ligada_em"]:
        inicio = datetime.datetime.fromisoformat(d["ligada_em"].replace("Z", "+00:00"))
        minutos = max(0, int((agora - inicio).total_seconds() // 60))
        duracao = f"{minutos // 60}h {minutos % 60:02d}min" if minutos >= 60 else f"{minutos} min"
        linhas.append(f"⏱️ Ligada há **{duracao}** (desde <t:{int(inicio.timestamp())}:t>)")
        if preco:
            linhas.append(f"💸 Esta sessão até agora: **≈ {_usd(minutos / 60 * preco)}**")
        linhas.append("💤 Desliga sozinha após 30 min sem uso do Claude.")
    elif d["estado"] == "stopped":
        quando = REGEX_DATA_GMT.search(d["transicao"])
        if d["motivo"] == "Client.InstanceInitiatedShutdown":
            como = "desligou sozinha (ficou parada)"
        elif d["motivo"] == "Client.UserInitiatedShutdown":
            como = "foi desligada por comando"
        else:
            como = "desligada"
        if quando:
            fim = datetime.datetime.strptime(quando.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
            linhas.append(f"🛑 {como.capitalize()} <t:{int(fim.timestamp())}:R> (<t:{int(fim.timestamp())}:t>)")
        else:
            linhas.append(f"🛑 {como.capitalize()}.")
        linhas.append("Use `/ligar` para subir de novo (~1 min).")

    custo = []
    if preco:
        custo.append(f"{_usd(preco, 3)}/h ligada")
    if d["disco_gb"]:
        custo.append(f"disco {d['disco_gb']} GB ≈ {_usd(d['disco_gb'] * PRECO_DISCO_GB_MES_USD)}/mês")
    if custo:
        linhas.append(f"-# {d['tipo']} · {' · '.join(custo)}")
    return "\n".join(linhas)


async def _em_thread(funcao, *args, **kwargs):
    return await asyncio.to_thread(funcao, *args, **kwargs)


def _faltando():
    """Nomes das variáveis obrigatórias que não chegaram ao bot (nunca mostra valores)."""
    valores = {"AWS_EC2_KEY_ID": AWS_EC2_KEY_ID, "AWS_EC2_SECRET": AWS_EC2_SECRET, "AWS_EC2_INSTANCE": AWS_EC2_INSTANCE}
    return [nome for nome, valor in valores.items() if not valor]


def _msg_sem_config(faltando):
    return (
        f"Faltam estas variáveis no ambiente: {', '.join(f'`{n}`' for n in faltando)}. "
        "Nem eu ligo máquina sem chave. (Na Discloud, variável nova só vale depois de um novo deploy.)"
    )


MSG_NAO_E_CRIADOR = "Essa máquina é do meu criador, saco de carne. Tira a mão."


# --- lógica comum: `enviar(texto)` manda uma mensagem e devolve um objeto com .edit(content=...) ---

async def _status(enviar):
    try:
        detalhes, login = await asyncio.gather(_em_thread(_detalhes), _linhas_login())
        await enviar(f"{_texto_status(detalhes)}\n{login}")
    except Exception as e:
        await enviar(f"A AWS me ignorou: `{e}`")


async def _ligar(enviar, privado):
    try:
        inicio = int(time.time())
        estado = await _em_thread(_estado)
        if estado in ("running", "pending"):
            await enviar(f"Já tá {ESTADOS[estado]}, gênio. Abre o app do Claude e vai trabalhar.")
            ligada_em = (await _em_thread(_detalhes))["ligada_em"].replace("Z", "+00:00")
            desde = int(datetime.datetime.fromisoformat(ligada_em).timestamp())
            await _avisar_login(privado, desde, 90)
            return
        if estado == "stopping":
            await enviar("Ela ainda tá desligando. Espera um minuto e manda ligar de novo.")
            return
        await _em_thread(_chamar_ec2, "StartInstances", **{"InstanceId.1": AWS_EC2_INSTANCE})
        msg = await enviar("🟡 Ligando a proapp-dev...")
        for _ in range(36):  # até 3 min
            await asyncio.sleep(5)
            estado = await _em_thread(_estado)
            if estado == "running":
                await msg.edit(
                    content="🟢 proapp-dev ligada. Conferindo o login do Claude (~1 min)... "
                    "Desliga sozinha após 30 min parada."
                )
                await _avisar_login(privado, inicio, 180)
                return
        await msg.edit(content=f"Demorou demais. Estado atual: {ESTADOS.get(estado, estado)}")
    except Exception as e:
        await enviar(f"Não consegui ligar: `{e}`")


async def _desligar(enviar):
    try:
        estado = await _em_thread(_estado)
        if estado in ("stopped", "stopping"):
            await enviar(f"Já tá {ESTADOS[estado]}. Quer que eu desligue o quê, a tua cabeça?")
            return
        await _em_thread(_chamar_ec2, "StopInstances", **{"InstanceId.1": AWS_EC2_INSTANCE})
        await enviar("🟠 Desligando a proapp-dev. Os arquivos ficam salvos no disco.")
    except Exception as e:
        await enviar(f"Não consegui desligar: `{e}`")


# --- comandos de ponto: .ligar / .desligar / .status (.maquina continua como apelido) ---

async def _pode_usar(ctx):
    if ctx.author.id != CRIADOR_ID:
        await ctx.send(MSG_NAO_E_CRIADOR)
        return False
    if faltando := _faltando():
        await ctx.send(_msg_sem_config(faltando))
        return False
    return True


@bot.command(name="status", aliases=["maquina"])
async def status(ctx):
    if await _pode_usar(ctx):
        await _status(ctx.send)


@bot.command(name="ligar")
async def ligar(ctx):
    if await _pode_usar(ctx):
        await _ligar(ctx.send, ctx.author.send)  # link do login vai por DM



@bot.command(name="tarefas")
async def tarefas(ctx):
    if await _pode_usar(ctx):
        await _tarefas(ctx.send, ctx.author.send)

@bot.command(name="desligar")
async def desligar(ctx):
    if await _pode_usar(ctx):
        await _desligar(ctx.send)


# --- comandos de barra: /ligar | /desligar | /status ---

async def _slash_pode_usar(interaction, so_eu=False):
    """Recusa quem não é o criador (resposta só ele vê) e já 'segura' a interação (AWS pode passar de 3 s)."""
    if interaction.user.id != CRIADOR_ID:
        await interaction.response.send_message(MSG_NAO_E_CRIADOR, ephemeral=True)
        return False
    if faltando := _faltando():
        await interaction.response.send_message(_msg_sem_config(faltando), ephemeral=True)
        return False
    await interaction.response.defer(thinking=True, ephemeral=so_eu)
    return True


def _enviar_slash(interaction, so_eu=False):
    async def enviar(texto):
        return await interaction.followup.send(texto, wait=True, ephemeral=so_eu)
    return enviar


@bot.tree.command(name="ligar", description="Liga a máquina proapp-dev (só o criador)")
async def slash_ligar(interaction: discord.Interaction):
    if await _slash_pode_usar(interaction):
        await _ligar(_enviar_slash(interaction), _enviar_slash(interaction, so_eu=True))



@bot.tree.command(name="tarefas", description="Liga a proapp-dev e abre o Claude nos teus cards do Linear (só o criador)")
async def slash_tarefas(interaction: discord.Interaction):
    if await _slash_pode_usar(interaction):
        await _tarefas(_enviar_slash(interaction), _enviar_slash(interaction, so_eu=True))

@bot.tree.command(name="desligar", description="Desliga a máquina proapp-dev (só o criador)")
async def slash_desligar(interaction: discord.Interaction):
    if await _slash_pode_usar(interaction):
        await _desligar(_enviar_slash(interaction))


@bot.tree.command(name="status", description="Mostra se a máquina proapp-dev está ligada (só o criador)")
async def slash_status(interaction: discord.Interaction):
    if await _slash_pode_usar(interaction):
        await _status(_enviar_slash(interaction))


@bot.tree.command(name="codigo", description="Envia à proapp-dev o código de login do Claude (só o criador)")
@app_commands.describe(codigo="Código mostrado depois de autorizar", conta="Conta do Claude")
@app_commands.choices(conta=[app_commands.Choice(name=n, value=c) for c, n in CONTAS_CLAUDE.items()])
async def slash_codigo(interaction: discord.Interaction, codigo: str, conta: str = next(iter(CONTAS_CLAUDE))):
    if not await _slash_pode_usar(interaction, so_eu=True):
        return
    enviar = _enviar_slash(interaction, so_eu=True)
    codigo = codigo.strip().strip("`")
    if not re.fullmatch(r"[A-Za-z0-9_\-.~#=+/%]{10,1000}", codigo):
        await enviar("Isso não parece o código do Claude. Copia ele inteiro.")
        return
    try:
        s = await _em_thread(_status_login, conta)
        if not s or s["estado"] != "link":
            await enviar("A máquina não está esperando código. Manda `/ligar` para conferir o login.")
            return
        await _em_thread(_gravar_codigo, conta, codigo)
        novo = await _esperar_status(conta, s["em"] + 1, 150)
        await enviar(_texto_login(conta, novo) if novo else "A máquina não respondeu. Confere com `/status` se ela está ligada.")
    except Exception as e:
        await enviar(f"Não consegui enviar o código: `{e}`")
