"""Testes do agendador/loop de movimentação (tools/camera_api.py), com a câmera simulada.
Rodar na raiz do repo:  python3 -m unittest discover -s tests -v"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest

os.environ.setdefault("RTSP_URL", "rtsp://camera.invalid/x")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import camera_api as c  # noqa: E402

PRESETS = [{"token": "1", "name": "Porta"}, {"token": "2", "name": "Quintal"}, {"token": "3", "name": "Garagem"}]
ALL = list(range(7))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        c.AUTO_FILE = os.path.join(self.tmp.name, "ptz-auto.json")
        self.calls, self.down = [], False

        def goto(tok):
            if self.down:
                raise c.CameraError("câmera inacessível")
            self.calls.append(tok)
        c.ptz.goto_preset, c.ptz.presets = goto, lambda: PRESETS
        self.a = c.Auto()

    def tearDown(self):
        self.tmp.cleanup()

    def ago(self, minutes):
        return (dt.datetime.now() - dt.timedelta(minutes=minutes)).strftime("%H:%M")

    def ahead(self, minutes):
        return (dt.datetime.now() + dt.timedelta(minutes=minutes)).strftime("%H:%M")

    def add(self, hhmm, tok="1", days=ALL, **kw):
        code, err = self.a.command({"action": "save_schedule", "time": hhmm, "token": tok, "days": days, **kw})
        self.assertEqual(code, 200, err)
        return self.a.st["schedules"][-1]["id"]


class Validacao(Base):
    def test_entradas_invalidas(self):
        bad = [{"action": "save_schedule", "time": "25:00", "token": "1", "days": [1]},
               {"action": "save_schedule", "time": "10:00", "token": "../x", "days": [1]},   # guardrail:allow (token de posição inválido, não é segredo)
               {"action": "save_schedule", "time": "10:00", "token": "1", "days": [9]},
               {"action": "save_schedule", "time": "10:00", "token": "1", "days": []},
               {"action": "save_schedule", "time": "10:00", "token": "1", "days": [1], "name": "<script>"},
               {"action": "set_mode", "mode": "xx"}, {"action": "nada"},
               {"action": "loop_config", "seconds": 5, "positions": ["1", "2"]},
               {"action": "loop_config", "seconds": True, "positions": ["1", "2"]},
               {"action": "loop_toggle", "running": True}]
        for b in bad:
            self.assertEqual(self.a.command(b)[0], 400, b)


class Agenda(Base):
    def test_desligado_nao_move(self):
        self.add(dt.datetime.now().strftime("%H:%M"))
        self.a._tick()
        self.assertEqual(self.calls, [])

    def test_dispara_no_horario_uma_vez_e_sobrevive_a_reinicio(self):
        self.a.command({"action": "set_mode", "mode": "sched"})
        sid = self.add(self.ahead(1))
        self.a.st["fired"].pop(sid, None)
        # simula a chegada do horário: a programação passa a estar "devida" agora
        now = dt.datetime.now() + dt.timedelta(minutes=1, seconds=2)
        due = self.a._due(now)
        self.assertIsNotNone(due)
        self.a._run_schedule(*due)
        self.assertEqual(self.calls, ["1"])
        self.assertIsNone(self.a._due(now), "não pode disparar 2x no mesmo dia")
        b = c.Auto()
        self.assertEqual(b.st["mode"], "sched")
        self.assertIsNone(b._due(now), "reinício não repete o que já executou")

    def test_criar_com_horario_passado_nao_dispara_na_hora(self):
        self.a.command({"action": "set_mode", "mode": "sched"})
        self.add(self.ago(2))
        self.a._tick()
        self.assertEqual(self.calls, [])

    def test_ligar_modo_agendado_nao_dispara_horario_antigo(self):
        self.add(self.ago(2))
        self.a.command({"action": "set_mode", "mode": "sched"})
        self.a._tick()
        self.assertEqual(self.calls, [])

    def test_reativar_nao_dispara_horario_antigo(self):
        self.a.command({"action": "set_mode", "mode": "sched"})
        sid = self.add(self.ago(2))
        self.a.command({"action": "toggle_schedule", "id": sid, "on": False})
        self.a.command({"action": "toggle_schedule", "id": sid, "on": True})
        self.a._tick()
        self.assertEqual(self.calls, [])

    def test_retry_quando_camera_volta(self):
        self.a.command({"action": "set_mode", "mode": "sched"})
        sid = self.add(self.ahead(1))
        now = dt.datetime.now() + dt.timedelta(minutes=1, seconds=2)
        self.down = True
        self.a._run_schedule(*self.a._due(now))
        self.assertEqual(self.a.st["history"], [], "enquanto tenta, não vira histórico")
        self.a.attempts[sid]["last"] = 0
        self.down = False
        self.a._run_schedule(*self.a._due(now))
        self.assertEqual(self.calls, ["1"])
        self.assertTrue(self.a.st["history"][0]["ok"])

    def test_retry_atravessa_a_meia_noite(self):
        self.a.command({"action": "set_mode", "mode": "sched"})
        self.add("23:58")
        self.a.st["fired"].clear()
        due = self.a._due(dt.datetime(2026, 12, 14, 0, 2, 0))
        self.assertIsNotNone(due)
        self.assertEqual(due[1], "2026-12-13")

    def test_manual_recente_adia(self):
        self.a.command({"action": "set_mode", "mode": "sched"})
        self.add(self.ahead(1))
        self.a.touch_manual()
        self.assertIsNone(self.a._due(dt.datetime.now() + dt.timedelta(minutes=1, seconds=2)))


class Loop(Base):
    def start(self, sec=10, pos=("1", "3", "2")):
        self.a.command({"action": "set_mode", "mode": "loop"})
        self.assertEqual(self.a.command({"action": "loop_config", "seconds": sec, "positions": list(pos)})[0], 200)
        self.assertEqual(self.a.command({"action": "loop_toggle", "running": True})[0], 200)

    def step(self):
        self.a.loop_next = 0
        self.a._tick()

    def test_gira_em_ordem_e_volta(self):
        self.start()
        for _ in range(4):
            self.step()
        self.assertEqual(self.calls, ["1", "3", "2", "1"])

    def test_pausa_com_uso_manual(self):
        self.start()
        self.step()
        n = len(self.calls)
        self.a.touch_manual()
        self.step()
        self.assertEqual(len(self.calls), n)

    def test_camera_fora_nao_inunda_historico_nem_disco(self):
        self.start()
        self.a.st["history"].clear()
        self.down = True
        saves = []
        orig = self.a._save
        self.a._save = lambda: (saves.append(1), orig())[1]
        for _ in range(8):
            self.step()
        self.assertEqual(len(self.a.st["history"]), 1)
        self.assertEqual(len(saves), 1)
        self.assertTrue(self.a.snapshot()["loop"]["error"])
        self.down = False
        self.step()
        self.assertEqual(self.a.snapshot()["loop"]["error"], "")

    def test_religa_sozinho_apos_reinicio(self):
        self.start()
        b = c.Auto()
        self.assertTrue(b.st["loop"]["running"])

    def test_desligar_modo_para_o_loop(self):
        self.start()
        self.a.command({"action": "set_mode", "mode": "off"})
        self.calls.clear()
        self.step()
        self.assertEqual(self.calls, [])

    def test_fora_da_janela_nao_gira(self):
        self.a.command({"action": "set_mode", "mode": "loop"})
        f, t = self.ahead(120), self.ahead(180)
        self.a.command({"action": "loop_config", "seconds": 10, "positions": ["1", "2"], "win_on": True, "win_from": f, "win_to": t})
        self.a.command({"action": "loop_toggle", "running": True})
        self.step()
        self.assertEqual(self.calls, [])


class Persistencia(Base):
    def test_falha_ao_gravar_desfaz_a_mudanca(self):
        self.a._save = lambda: False
        code, _ = self.a.command({"action": "set_mode", "mode": "loop"})
        self.assertEqual(code, 500)
        self.assertEqual(self.a.st["mode"], "off")

    def test_arquivo_corrompido_usa_o_bak_ou_desliga(self):
        self.a.command({"action": "set_mode", "mode": "sched"})
        self.add("10:00")                                   # 2 gravações -> existe .bak com o estado anterior
        with open(c.AUTO_FILE, "w") as f:
            f.write("{lixo")
        b = c.Auto()
        self.assertEqual(b.st["mode"], "sched", "recuperou do .bak")
        os.remove(c.AUTO_FILE + ".bak")
        self.assertEqual(c.Auto().st["mode"], "off", "sem nada legível, começa desligado")

    def test_item_invalido_nao_derruba_o_resto(self):
        self.a.command({"action": "set_mode", "mode": "sched"})
        self.add("10:00")
        with open(c.AUTO_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        raw["schedules"].append("lixo")
        raw["schedules"].append({"time": "99:99"})
        with open(c.AUTO_FILE, "w", encoding="utf-8") as f:
            json.dump(raw, f)
        b = c.Auto()
        self.assertEqual(b.st["mode"], "sched")
        self.assertEqual(len(b.st["schedules"]), 1)

    def test_usa_fsync(self):
        import inspect
        self.assertIn("fsync", inspect.getsource(c.Auto._save))


if __name__ == "__main__":
    unittest.main()
