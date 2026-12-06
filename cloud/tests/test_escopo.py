"""
Testes do escopo por dono (app/api/escopo.py), com duas estufas de donos
diferentes:

1. /leituras devolve só as leituras dos dispositivos do usuário;
2. /diagnosticos, idem;
3. /alertas, idem, para alertas de diagnóstico e de leitura;
4. /dispositivos lista só os dispositivos do usuário;
5. PATCH /alertas/{id}/lido em alerta de outro dono responde 404 sem
   alterar o alerta;
6. o administrador vê tudo;
7. alerta de leitura sem foto (leitura de 15 minutos) chega ao dono e
   continua invisível para o vizinho.
"""

from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import criar_access_token, gerar_hash_senha
from app.db.models import (
    Alerta,
    Diagnostico,
    Dispositivo,
    LeituraAmbiental,
    RegistroImagem,
    Usuario,
)
from app.db.session import engine
from app.main import app

AGORA = datetime.now(timezone.utc)


async def _montar_estufa(sessao: AsyncSession, *, email: str, device_id: str) -> dict:
    """Cria um produtor dono de um dispositivo, com uma captura que
    gera uma leitura, um diagnóstico e um alerta de cada tipo."""
    usuario = Usuario(
        email=email,
        senha_hash=gerar_hash_senha("x"),
        papel="produtor",
        email_verificado=True,
    )
    sessao.add(usuario)
    await sessao.flush()

    sessao.add(Dispositivo(device_id=device_id, usuario_id=usuario.id, nome=f"Estufa {email}"))

    registro = RegistroImagem(
        device_id=device_id,
        idempotency_key=f"captura-{device_id}",
        caminho_arquivo=f"{device_id}/foto.jpg",
        capturado_em=AGORA,
        criado_em=AGORA,
    )
    sessao.add(registro)
    await sessao.flush()

    leitura = LeituraAmbiental(
        device_id=device_id,
        registro_imagem_id=registro.id,
        temperatura_c=30.0,
        criado_em=AGORA,
    )
    diagnostico = Diagnostico(
        registro_imagem_id=registro.id,
        classe_prevista="pinta_preta",
        confianca=0.9,
        recomendacao=None,
        criado_em=AGORA,
    )
    sessao.add_all([leitura, diagnostico])
    await sessao.flush()

    alerta_doenca = Alerta(
        diagnostico_id=diagnostico.id,
        titulo=f"Doenca em {device_id}",
        descricao="x",
        severidade="alta",
    )
    alerta_ambiental = Alerta(
        leitura_id=leitura.id,
        titulo=f"Calor em {device_id}",
        descricao="x",
        severidade="media",
    )
    sessao.add_all([alerta_doenca, alerta_ambiental])
    await sessao.flush()

    # Os ids são lidos antes do commit: depois dele os atributos expiram e
    # o acesso dispararia carregamento fora do contexto async.
    dados = {
        "usuario_id": usuario.id,
        "token": criar_access_token(usuario.id, "produtor"),
        "alerta_doenca_id": alerta_doenca.id,
        "alerta_ambiental_id": alerta_ambiental.id,
    }

    await sessao.commit()
    return dados


async def _duas_estufas() -> tuple[dict, dict]:
    async with AsyncSession(engine) as sessao:
        ana = await _montar_estufa(sessao, email="ana@teste.com", device_id="pi-da-ana")
        bento = await _montar_estufa(sessao, email="bento@teste.com", device_id="pi-do-bento")
    return ana, bento


def _cabecalho(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def test_leituras_so_mostram_o_dispositivo_do_proprio_produtor():
    ana, bento = await _duas_estufas()

    with TestClient(app) as client:
        da_ana = client.get("/leituras", headers=_cabecalho(ana["token"])).json()
        do_bento = client.get("/leituras", headers=_cabecalho(bento["token"])).json()

    assert [item["device_id"] for item in da_ana] == ["pi-da-ana"]
    assert [item["device_id"] for item in do_bento] == ["pi-do-bento"]


async def test_diagnosticos_so_mostram_o_dispositivo_do_proprio_produtor():
    ana, bento = await _duas_estufas()

    with TestClient(app) as client:
        da_ana = client.get("/diagnosticos", headers=_cabecalho(ana["token"])).json()

    assert len(da_ana) == 1
    assert da_ana[0]["caminho_arquivo"].startswith("pi-da-ana/")


async def test_alertas_so_mostram_os_do_proprio_produtor():
    ana, bento = await _duas_estufas()

    with TestClient(app) as client:
        da_ana = client.get("/alertas", headers=_cabecalho(ana["token"])).json()

    titulos = {item["titulo"] for item in da_ana if not item["sintetico"]}
    # Os dois caminhos de ligacao (via diagnostico e via leitura) devem
    # aparecer para a dona, e nenhum do vizinho.
    assert titulos == {"Doenca em pi-da-ana", "Calor em pi-da-ana"}
    assert not any("bento" in titulo for titulo in titulos)


async def test_dispositivos_so_mostram_os_do_proprio_produtor():
    ana, bento = await _duas_estufas()

    with TestClient(app) as client:
        da_ana = client.get("/dispositivos", headers=_cabecalho(ana["token"])).json()

    assert [item["device_id"] for item in da_ana] == ["pi-da-ana"]


async def test_marcar_alerta_de_outro_produtor_responde_404_e_nao_altera_nada():
    ana, bento = await _duas_estufas()
    alerta_alheio = ana["alerta_doenca_id"]

    with TestClient(app) as client:
        resposta = client.patch(
            f"/alertas/{alerta_alheio}/lido", headers=_cabecalho(bento["token"])
        )

    # 404 (e nao 403) de proposito: 403 confirmaria que o id existe.
    assert resposta.status_code == 404

    async with AsyncSession(engine) as sessao:
        lido = await sessao.scalar(select(Alerta.lido).where(Alerta.id == alerta_alheio))
    assert lido is False, "o alerta do outro produtor nao pode ter sido marcado como lido"


async def test_dono_continua_conseguindo_marcar_o_proprio_alerta_como_lido():
    ana, _ = await _duas_estufas()

    with TestClient(app) as client:
        resposta = client.patch(
            f"/alertas/{ana['alerta_ambiental_id']}/lido", headers=_cabecalho(ana["token"])
        )

    assert resposta.status_code == 200
    assert resposta.json()["lido"] is True


async def test_administrador_enxerga_os_dados_de_todos_os_produtores():
    ana, bento = await _duas_estufas()

    async with AsyncSession(engine) as sessao:
        admin = Usuario(
            email="admin@teste.com",
            senha_hash=gerar_hash_senha("x"),
            papel="administrador",
            email_verificado=True,
        )
        sessao.add(admin)
        await sessao.commit()
        await sessao.refresh(admin)
        token_admin = criar_access_token(admin.id, admin.papel)

    with TestClient(app) as client:
        leituras = client.get("/leituras", headers=_cabecalho(token_admin)).json()
        dispositivos = client.get("/dispositivos", headers=_cabecalho(token_admin)).json()

    assert {item["device_id"] for item in leituras} == {"pi-da-ana", "pi-do-bento"}
    assert {item["device_id"] for item in dispositivos} == {"pi-da-ana", "pi-do-bento"}


async def test_alerta_de_leitura_sem_foto_aparece_so_para_o_dono():
    """As leituras de 15 minutos chegam sem foto (registro_imagem_id nulo).
    O alerta gerado por elas tem que chegar ao dono pelo device_id da
    própria leitura, sem depender de uma captura, e continuar invisível
    para o vizinho."""
    ana, bento = await _duas_estufas()

    async with AsyncSession(engine) as sessao:
        leitura = LeituraAmbiental(
            device_id="pi-da-ana",
            registro_imagem_id=None,
            idempotency_key="leitura-15min-ana",
            umidade_solo_pct=5.0,
            criado_em=AGORA,
        )
        sessao.add(leitura)
        await sessao.flush()
        alerta = Alerta(
            leitura_id=leitura.id,
            titulo="Solo seco em pi-da-ana",
            descricao="x",
            severidade="alta",
        )
        sessao.add(alerta)
        await sessao.flush()
        alerta_id = alerta.id
        await sessao.commit()

    with TestClient(app) as client:
        da_ana = client.get("/alertas", headers=_cabecalho(ana["token"])).json()
        do_bento = client.get("/alertas", headers=_cabecalho(bento["token"])).json()
        marcado_pelo_bento = client.patch(
            f"/alertas/{alerta_id}/lido", headers=_cabecalho(bento["token"])
        )
        marcado_pela_ana = client.patch(
            f"/alertas/{alerta_id}/lido", headers=_cabecalho(ana["token"])
        )

    assert "Solo seco em pi-da-ana" in {item["titulo"] for item in da_ana}
    assert "Solo seco em pi-da-ana" not in {item["titulo"] for item in do_bento}
    assert marcado_pelo_bento.status_code == 404
    assert marcado_pela_ana.status_code == 200
    assert marcado_pela_ana.json()["lido"] is True
