# -*- coding: utf-8 -*-
"""
Este módulo contém uma classe InfraspeakAPI para:
- Buscar "trabalhos" (works) ativos
- Atualizar um trabalho específico via PATCH
- Filtrar trabalhos por critério (ex.: por nome conter "A CADA 1H")
- Persistir logs de falhas

TODAS as funções estão comentadas em português para facilitar manutenção
e customização (incluindo como trocar o campo de filtro, por exemplo,
para "funcionária").

Dependências:
    - requests
    - json
    - time
    - typing (List, Dict, Any, Tuple, Optional)
    - datetime (datetime)
"""
import os
from dotenv import load_dotenv
import requests
import json
import time
from typing import List, Dict, Any, Tuple, Optional
from datetime import datetime


class InfraspeakAPI:
    def __init__(
        self,
        base_url: str,
        bearer_token: str,
        default_local_id: Optional[str] = None,
        default_calendar_id: Optional[str] = None,
    ):
        """
        Construtor da API.

        Parâmetros:
        - base_url: base da API (ex.: https://api.infraspeak.com/v3)
        - bearer_token: token Bearer para autenticação (⚠️ não versionar em repositório)
        - default_local_id: fallback para local_id quando não for possível inferir (lista de strings)
        - default_calendar_id: fallback para calendar_id quando for exigido e não for possível inferir

        A classe também cria dois índices em memória:
        - calendar_by_entity: mapeia entity_id -> calendar_id
        - calendar_by_client: mapeia client_id -> calendar_id
        Esses índices são populados a partir de works pré-existentes para facilitar inferência.
        """
        self.base_url = base_url.rstrip("/")
        self.default_local_id = default_local_id        # ex.: "321169"
        self.default_calendar_id = default_calendar_id  # ex.: "12345"

        # Índices para inferir calendar_id automaticamente a partir de listas prévias
        self.calendar_by_entity: Dict[str, str] = {}
        self.calendar_by_client: Dict[str, str] = {}

        # Cabeçalhos padrão usados nas requisições. Alguns valores imitam o cliente web.
        # Se a API validar "X-IS-Client" e "X-IS-Version", mantenha-os atualizados se necessário.
        self.headers = {
            "Authorization": f"Bearer {bearer_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "pt-BR",
            "Origin": "https://new.infraspeak.com",
            "Referer": "https://new.infraspeak.com/",
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 6.0; Nexus 5 Build/MRA58N) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/139.0.0.0 Mobile Safari/537.36 Edg/139.0.0.0"
            ),
            "X-IS-Client": "WEB_CORE_CLIENT",
            "X-IS-Version": "v0.218.1684",
            "X-Timezone": "America/Recife",
        }

    # -------------------------
    # Utils (funções utilitárias)
    # -------------------------
    @staticmethod
    def _debug_keys(prefix: str, obj: Any) -> None:
        """
        Imprime chaves ou tipo do objeto para debug estruturado do payload da API.

        Ex.:
            _debug_keys("GET root", data)  -> mostra as chaves que existem no dicionário raiz.
        """
        try:
            if isinstance(obj, dict):
                print(f"{prefix} keys: {list(obj.keys())}")
            else:
                print(f"{prefix} type: {type(obj)}")
        except Exception:
            # Evita quebrar o fluxo caso o log falhe
            pass

    @staticmethod
    def _first(*vals):
        """
        Retorna o primeiro valor não-nulo/não-vazio de uma lista de candidatos.
        Útil para "pegar o primeiro que estiver preenchido".
        """
        for v in vals:
            if v not in (None, ""):
                return v
        return None

    @staticmethod
    def _get_field_anyshape(work: Dict[str, Any], key: str):
        """
        Lê um campo 'key' tentando lidar com formatos comuns que a API pode retornar:
        - raiz simples: work[key]
        - JSON:API: work["data"]["attributes"][key] ou work["data"][key]
        - root + attributes: work["attributes"][key]

        Observação:
        - Para o caso especial de key == "_type", quando o formato é JSON:API,
          devolve `data["type"]` (tipo do recurso).
        """
        # 1) formato raiz simples
        if key in work:
            return work.get(key)

        # 2) formato JSON:API
        data = work.get("data")
        if isinstance(data, dict):
            if key == "_type":
                # Em JSON:API, a "type" no nível de "data" é o tipo do recurso (ex.: "works")
                return data.get("type")
            attrs = data.get("attributes", {}) or {}
            if key in attrs:
                return attrs.get(key)
            return data.get(key)

        # 3) formato root + attributes
        attrs = work.get("attributes")
        if isinstance(attrs, dict) and key in attrs:
            return attrs.get(key)

        # 4) fallback (se nada acima funcionou)
        return work.get(key)

    @staticmethod
    def _fmt_dt(value) -> Optional[str]:
        """
        Converte um valor de data/horário em string 'YYYY-MM-DDTHH:MM:SS' (ou None se inválido).
        Aceita string com 'T' (ISO-like), com espaço (converte para 'T'), ou datetime.
        """
        if value in (None, "", 0, False):
            return None
        if isinstance(value, str):
            s = value.strip()
            if "T" in s:
                # Se houver fração de segundos, remove
                if "." in s:
                    s = s.split(".")[0]
                return s
            if " " in s:
                s = s.replace(" ", "T")
            # Garante 19 caracteres (YYYY-MM-DDTHH:MM:SS)
            return s[:19] if len(s) >= 19 else None
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%dT%H:%M:%S")
        return None

    def _sanitize_recurrence(self, rec: Any) -> Any:
        """
        Normaliza datas do objeto 'recurrence' (quando for dict).
        Remove chaves com datas inválidas e formata corretamente DTSTART/UNTIL.
        """
        if not isinstance(rec, dict):
            return rec
        out = dict(rec)
        for key in ("DTSTART", "UNTIL"):
            if key in out:
                newv = self._fmt_dt(out[key])
                if newv is None:
                    out.pop(key, None)  # remove se inválido
                else:
                    out[key] = newv    # normaliza
        return out

    def _extract_body_flat(self, current_work: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
        """
        Constrói um corpo 'flat' (plano) semelhante ao que o front envia no PATCH:
          - 'type' (PLAN/CYCLIC/ADHOC/...)
          - '_type' = 'works' (tipo do recurso)
          - demais atributos vindos do GET

        Retorna:
          (body_flat, origem_detectada)
          onde 'origem_detectada' é uma string para log (jsonapi:data | root:attributes | flat)
        """
        origin = "unknown"

        # 1) Formato JSON:API (objeto com raiz "data")
        if isinstance(current_work, dict) and isinstance(current_work.get("data"), dict):
            origin = "jsonapi:data"
            node = current_work["data"]
            attrs = node.get("attributes", {}) or {}
            body = {}

            # Copia os atributos
            for k, v in attrs.items():
                body[k] = v

            body["_type"] = "works"  # tipo do recurso no plural

            # 'type' do plano fica em attributes (ex.: CYCLIC/PLAN/ADHOC)
            if "type" not in body and "type" in attrs:
                body["type"] = attrs["type"]

            # Mantém o id se houver
            if "id" in node:
                body["id"] = node["id"]

            return body, origin

        # 2) Formato root + attributes (sem 'data')
        if isinstance(current_work, dict) and isinstance(current_work.get("attributes"), dict):
            origin = "root:attributes"
            attrs = current_work["attributes"] or {}
            body = {}

            for k, v in attrs.items():
                body[k] = v

            body["_type"] = "works"

            # Se current_work["type"] existir e não for 'works', pode ser o type do plano
            if "type" not in body and "type" in current_work and current_work["type"] != "works":
                body["type"] = current_work["type"]

            if "id" in current_work:
                body["id"] = current_work["id"]

            return body, origin

        # 3) Fallback: já vem flat
        origin = "flat"
        body = dict(current_work)
        body["_type"] = "works"
        return body, origin

    def _ensure_required(self, body: Dict[str, Any], current_raw: Dict[str, Any]) -> Tuple[bool, List[str]]:
        """
        Garante campos obrigatórios para o PATCH, inferindo quando possível.
        Exigências tratadas:
            - _type = 'works' (sempre)
            - type do PLANO (PLAN/CYCLIC/ADHOC/...)
            - local_id (lista com 1+ itens): tenta inferir de entity_id
            - calendar_id: exigido para PLAN e CYCLIC (tenta inferir por entity_id/client_id/defalt)
            - recurrence (se type == CYCLIC): normaliza datas e exige DTSTART

        Retorna:
            (ok, missing_list)
        """
        missing = []

        # _type sempre 'works'
        body["_type"] = "works"

        # type do plano (não confundir com o tipo do recurso)
        plan_type = self._first(
            body.get("type"),
            self._get_field_anyshape(current_raw, "type"),
        )
        if plan_type == "works":  # corrige caso venha o tipo do recurso no lugar
            plan_type = None
        if not plan_type:
            missing.append("type (PLAN/CYCLIC/ADHOC)")
        else:
            body["type"] = plan_type

        # local_id: exige lista com pelo menos 1 item
        loc = body.get("local_id")
        if not loc or (isinstance(loc, list) and len(loc) == 0):
            entity_id = self._get_field_anyshape(current_raw, "entity_id")
            if entity_id:
                body["local_id"] = [str(entity_id)]
                print(f"   🧭 local_id inferido de entity_id: {body['local_id']}")
            elif self.default_local_id:
                body["local_id"] = [str(self.default_local_id)]
                print(f"   🧭 local_id definido pelo padrão: {body['local_id']}")
            else:
                missing.append("local_id (ex.: ['321169'])")

        # calendar_id: passa a ser exigido para PLAN e CYCLIC
        cal = body.get("calendar_id")
        if not cal and body.get("type") in {"CYCLIC", "PLAN"}:
            entity_id = self._get_field_anyshape(current_raw, "entity_id")
            client_id = self._get_field_anyshape(current_raw, "client_id")

            chosen = None
            # 1) tenta por entity_id via índice montado
            if entity_id and str(entity_id) in self.calendar_by_entity:
                chosen = self.calendar_by_entity[str(entity_id)]
                print(f"   🗓️ calendar_id inferido por entity_id={entity_id}: {chosen}")
            # 2) tenta por client_id via índice montado
            elif client_id and str(client_id) in self.calendar_by_client:
                chosen = self.calendar_by_client[str(client_id)]
                print(f"   🗓️ calendar_id inferido por client_id={client_id}: {chosen}")
            # 3) usa padrão se houver
            elif self.default_calendar_id:
                chosen = str(self.default_calendar_id)
                print(f"   🗓️ calendar_id definido pelo padrão: {chosen}")

            if chosen:
                body["calendar_id"] = chosen
            else:
                missing.append("calendar_id")

        # recurrence: normaliza e exige DTSTART se type == CYCLIC
        if isinstance(body.get("recurrence"), dict):
            body["recurrence"] = self._sanitize_recurrence(body["recurrence"])
            if body.get("type") == "CYCLIC":
                dtstart = body["recurrence"].get("DTSTART")
                if not dtstart:
                    missing.append("recurrence.DTSTART (YYYY-MM-DDTHH:MM:SS)")
        else:
            if body.get("type") == "CYCLIC":
                missing.append("recurrence")

        return (len(missing) == 0), missing

    # -------------------------
    # Indexação de calendários
    # -------------------------
    def index_calendars_from_works(self, works: List[Dict[str, Any]]) -> None:
        """
        Constrói índices auxiliares (em memória) para calendar_id:
            - calendar_by_entity[entity_id] = calendar_id
            - calendar_by_client[client_id] = calendar_id

        A ideia é usar esses índices ao montar o PATCH caso calendar_id
        seja obrigatório e não venha no payload do GET.
        """
        count_e = 0
        count_c = 0
        for w in works:
            cal = self._get_field_anyshape(w, "calendar_id")
            if not cal:
                continue
            ent = self._get_field_anyshape(w, "entity_id")
            cli = self._get_field_anyshape(w, "client_id")
            if ent is not None:
                k = str(ent)
                if k not in self.calendar_by_entity:
                    self.calendar_by_entity[k] = str(cal)
                    count_e += 1
            if cli is not None:
                k = str(cli)
                if k not in self.calendar_by_client:
                    self.calendar_by_client[k] = str(cal)
                    count_c += 1
        print(f"📚 Indexados calendar_id por entity_id: {count_e} | por client_id: {count_c}")

    # -------------------------
    # Chamadas de API
    # -------------------------
    def get_active_works(self, limit: int = 100000) -> List[Dict[str, Any]]:
        """
        Busca trabalhos "ativos" na API.

        - Tenta ser resiliente a diferentes formatos de resposta:
            * dict com chave "data", "works" ou "items"
            * lista simples
            * fallback para dict simples

        Retorna:
            lista de works (cada work pode estar em diferentes "shapes")
        """
        url = f"{self.base_url}/works/active?limit={limit}"
        try:
            r = requests.get(url, headers=self.headers)
            r.raise_for_status()
            data = r.json()

            if isinstance(data, dict):
                # Prioriza chaves esperadas com listas
                for key in ("data", "works", "items"):
                    if key in data and isinstance(data[key], list):
                        works = data[key]
                        print(f"✅ Total de trabalhos encontrados: {len(works)} (via '{key}')")
                        return works
                # Se for dict único, embrulha em lista
                works = [data]
                print(f"✅ Total de trabalhos encontrados: {len(works)} (dict fallback)")
                return works
            elif isinstance(data, list):
                print(f"✅ Total de trabalhos encontrados: {len(data)} (lista)")
                return data
            else:
                print("⚠️ Resposta inesperada para works/active; retornando lista vazia.")
                return []
        except requests.RequestException as e:
            print(f"❌ Erro ao buscar trabalhos ativos: {e}")
            return []

    def update_work(self, work_id: str, partial_updates: Dict[str, Any]) -> Tuple[bool, str]:
        """
        Aplica PATCH em um work específico.

        Fluxo:
        1) GET do work atual para entender o formato (JSON:API, root+attributes, etc.)
        2) Constrói 'body flat' com _extract_body_flat()
        3) Injeta alterações desejadas (partial_updates)
        4) Garante campos obrigatórios com _ensure_required()
        5) PATCH
        6) (Opcional) GET novamente para verificar campos críticos
        """
        url = f"{self.base_url}/works/{work_id}"
        try:
            # --- GET atual
            print("   🔍 Buscando estrutura atual do trabalho...")
            g = requests.get(url, headers=self.headers)
            if g.status_code != 200:
                return False, f"GET {url} falhou com status {g.status_code}"
            current = g.json()

            # Debug do "shape" de resposta
            self._debug_keys("   🔍 GET root", current)
            if isinstance(current, dict) and "data" in current:
                self._debug_keys("   🔍 GET data", current.get("data"))
                if isinstance(current.get("data"), dict) and "attributes" in current["data"]:
                    self._debug_keys("   🔍 GET data.attributes", current["data"].get("attributes"))
            elif isinstance(current, dict) and "attributes" in current:
                self._debug_keys("   🔍 GET attributes", current.get("attributes"))

            # --- Extrai body flat e injeta alterações (partial_updates)
            body, origin = self._extract_body_flat(current)
            print(f"   🔧 Forma detectada: {origin}")
            for k, v in partial_updates.items():
                body[k] = v

            # --- Garante obrigatórios e tenta inferir faltantes
            ok, missing = self._ensure_required(body, current)
            print("   ✅ Campos críticos no PATCH:")
            print(f"      _type: {body.get('_type')}")
            print(f"      type : {body.get('type')}")
            if not ok:
                msg = f"Campos obrigatórios ausentes/ inválidos: {', '.join(missing)}"
                print(f"   ⛔ {msg}")
                return False, msg

            # Log sucinto com apenas os campos alterados
            print("   📤 Enviando PATCH (resumo dos campos alterados):")
            print(json.dumps({k: body[k] for k in partial_updates.keys()}, indent=2, ensure_ascii=False))

            p = requests.patch(url, headers=self.headers, json=body)
            print(f"   📥 Status da resposta: {p.status_code}")
            try:
                resp_json = p.json()
                print("   📥 Resposta da API:")
                print(json.dumps(resp_json, indent=2, ensure_ascii=False))
            except Exception:
                print(f"   📥 Resposta (texto): {p.text}")

            if p.status_code not in (200, 201):
                return False, p.text or f"HTTP {p.status_code}"

            # --- Verificação pós-PATCH (best effort)
            time.sleep(0.8)
            vg = requests.get(url, headers=self.headers)
            if vg.status_code == 200:
                updated = vg.json()
                check_skills = self._get_field_anyshape(updated, "technical_skill_id")
                check_auto = self._get_field_anyshape(updated, "auto_close")
                check_cc = self._get_field_anyshape(updated, "cost_center_id")
                print("   🔎 Pós-atualização:")
                print(f"      technical_skill_id: {check_skills}")
                print(f"      auto_close        : {check_auto}")
                print(f"      cost_center_id    : {check_cc}")

            return True, ""

        except requests.RequestException as e:
            # Extrai corpo de erro, se disponível
            err = ""
            if getattr(e, "response", None) is not None:
                try:
                    err = e.response.text
                except Exception:
                    err = str(e)
            else:
                err = str(e)
            return False, err

    def filter_test_works(self, works: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        FILTRO ATUAL (como está no seu código):
        - Percorre a lista de works, tenta obter o 'name' (lidando com diferentes formatos)
        - Mantém apenas aqueles cujo nome contém "A CADA 1H" (case-insensitive)

        >>> Como alterar o CAMPO buscado (ex.: para "funcionária"):
            1) Descubra QUAL é o nome do campo que chega no payload para "funcionária".
               Exemplos comuns (depende do endpoint):
                   - "employee_name"
                   - "assignee_name"
                   - "responsible" / "responsible_name"
                   - "technician_name"
            2) Substitua a lógica que hoje obtém 'name' por uma que obtenha esse campo.
               Você pode usar self._get_field_anyshape(work, "NOME_DO_CAMPO").
            3) Troque a substring "A CADA 1H" pelo termo desejado (ex.: "FUNCIONÁRIA").

        Exemplo rápido A (trocar por 'employee_name'):
            employee = self._get_field_anyshape(work, "employee_name")
            if employee and "FUNCIONÁRIA" in employee.upper():
                test_works.append(work)

        Exemplo rápido B (vários candidatos de campo):
            for field in ["employee_name","assignee_name","responsible_name"]:
                txt = self._get_field_anyshape(work, field)
                if txt and "FUNCIONÁRIA" in txt.upper():
                    test_works.append(work); break

        Abaixo, deixei o filtro original inalterado e 100% comentado.
        Mais abaixo no arquivo há uma função opcional e genérica:
        `filter_works_by_field_contains()` — que recebe a lista de campos
        candidatos e o termo, e você pode chamá-la no lugar desta.
        """
        test_works = []
        for work in works:
            # Tenta obter "name" em múltiplos formatos:
            # - work["attributes"]["name"]
            # - work["data"]["attributes"]["name"]
            # - work["name"]
            name = (
                (work.get("attributes", {}) or {}).get("name")
                or (work.get("data", {}).get("attributes", {}) if isinstance(work.get("data"), dict) else {}).get("name")
                or work.get("name")
            )
            # Se encontrou nome, testa substring "A CADA 1H" (case-insensitive)
            if name and "A CADA 1H" in name.upper():
                test_works.append(work)
                print(f"📋 Encontrado: {name}")

        print(f"🔍 Encontrados {len(test_works)} trabalhos com 'A CADA 1H' no nome")
        return test_works

    # ===== OPCIONAL: filtro genérico e configurável por campo =====
    def filter_works_by_field_contains(
        self,
        works: List[Dict[str, Any]],
        field_candidates: List[str],
        term: str,
        min_one: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Filtro genérico: mantém o work se QUALQUER dos campos em 'field_candidates'
        contiver a substring 'term' (case-insensitive).

        Parâmetros:
        - works: lista de trabalhos retornados pela API
        - field_candidates: lista de nomes de campo que você quer testar, ex.:
              ["employee_name", "assignee_name", "responsible_name", "name"]
        - term: termo a procurar (ex.: "FUNCIONÁRIA" ou "A CADA 1H")
        - min_one: se True, basta UM campo conter o termo; se False, exigiria todos (Geralmente True)

        Retorna:
        - Lista de works filtrados
        """
        result = []
        term_up = (term or "").upper()
        for w in works:
            found = False
            for field in field_candidates:
                txt = self._get_field_anyshape(w, field)
                if isinstance(txt, str) and term_up in txt.upper():
                    found = True
                    break
            if found:
                # Log opcional: tenta exibir um rótulo amigável
                label = (
                    self._get_field_anyshape(w, "name")
                    or self._get_field_anyshape(w, "id")
                    or "N/A"
                )
                print(f"📋 Match ({term}): {label}")
                result.append(w)
        print(f"🔍 Encontrados {len(result)} trabalhos com '{term}' em {field_candidates}")
        return result

    def save_failed_work(self, work_data: Dict[str, Any], error_message: str, attempt_data: Dict[str, Any]) -> None:
        """
        Persiste em 'trabalhos_falharam.json' um registro de tentativa que falhou,
        incluindo:
            - timestamp
            - id e nome do trabalho (quando possível)
            - status sugerido
            - mensagem de erro
            - dados que tentamos aplicar no PATCH
            - alguns valores atuais do recurso para ajudar na análise
        """
        failed_work = {
            "timestamp": datetime.now().isoformat(),
            "work_id": work_data.get("id"),
            "work_name": (work_data.get("attributes") or {}).get("name", work_data.get("name", "N/A")),
            "status": "[REVISAR]",
            "error_message": error_message,
            "attempt_data": attempt_data,
            "current_values": {
                "technical_skill_id": self._get_field_anyshape(work_data, "technical_skill_id"),
                "auto_close": self._get_field_anyshape(work_data, "auto_close"),
                "cost_center_id": self._get_field_anyshape(work_data, "cost_center_id"),
            },
        }
        try:
            with open("trabalhos_falharam.json", "r", encoding="utf-8") as f:
                failed_works = json.load(f)
        except FileNotFoundError:
            failed_works = []
        failed_works.append(failed_work)
        with open("trabalhos_falharam.json", "w", encoding="utf-8") as f:
            json.dump(failed_works, f, indent=2, ensure_ascii=False)
        print("📝 Trabalho falhado salvo em 'trabalhos_falharam.json'")

    def process_test_works(self, works: List[Dict[str, Any]]) -> None:
        """
        Aplica um pacote fixo de alterações (partial_updates) em cada work da lista:
            - technical_skill_id (lista de IDs)
            - auto_close = True
            - cost_center_id = "44510"

        Fluxo:
            - Para cada work com ID válido, chama update_work()
            - Salva falhas e pula quando faltarem campos obrigatórios
            - Aguarda 0,8s entre operações (throttle)
            - Ao final, imprime um resumo
        """
        partial_updates = {
            "technical_skill_id": [
                "1570", "1571", "938", "935", "936", "937", "939",
                "1087", "1088", "1089", "1093", "3917", "10857", "1096", "1152"
            ],
            "auto_close": True,
            "cost_center_id": "44510",
        }

        print(f"📝 Iniciando atualização de {len(works)} trabalhos...")
        ok_count = 0
        skipped_count = 0

        for w in works:
            # Obtém ID e um label amigável (nome)
            work_id = w.get("id")
            name = (
                (w.get("attributes", {}) or {}).get("name")
                or (w.get("data", {}).get("attributes", {}) if isinstance(w.get("data"), dict) else {}).get("name")
                or w.get("name")
                or "N/A"
            )
            if not work_id:
                print(f"⚠️ Trabalho sem ID válido: {name}")
                skipped_count += 1
                continue

            print(f"🔄 Atualizando: {name} (ID: {work_id})")
            ok, err = self.update_work(work_id, partial_updates)
            if ok:
                print(f"✅ Sucesso em {name}")
                ok_count += 1
            else:
                if "Campos obrigatórios ausentes" in err:
                    print(f"⏭️  Pulado {name}: {err}")
                    self.save_failed_work(w, err, partial_updates)
                    skipped_count += 1
                else:
                    print(f"❌ Falha em {name}: {err}")
                    self.save_failed_work(w, err, partial_updates)
            time.sleep(0.8)

        print("\n🎯 Resumo da operação:")
        print(f"   Total: {len(works)}")
        print(f"   Sucesso: {ok_count}")
        print(f"   Pulados (faltando campos obrigatórios): {skipped_count}")
        print(f"   Falhas: {len(works) - ok_count - skipped_count}")


def main():
    """
    Ponto de entrada do script.

    Passos:
    1) Instancia a API com BASE_URL e BEARER_TOKEN
    2) Busca works ativos
    3) Indexa calendars por entity_id/client_id (para inferir em PATCH)
    4) Filtra a lista (por nome, como está)
    5) Aplica atualizações nos trabalhos filtrados
    """
    BASE_URL = "https://api.infraspeak.com/v3"

    load_dotenv()
    BEARER_TOKEN = os.environ.get("INFRASPEAK_TOKEN")

    api = InfraspeakAPI(
        BASE_URL,
        BEARER_TOKEN,
        default_local_id=None,        # ex.: "321169" (fallback para local_id quando faltar)
        default_calendar_id=None,     # ex.: "12345"  (fallback para calendar_id em PLAN/CYCLIC)
    )

    print("📡 Buscando trabalhos ativos...")
    works = api.get_active_works()
    if not works:
        print("❌ Nenhum trabalho encontrado.")
        return

    # **NOVIDADE**: monta índices de calendar_id por entity_id/client_id para inferir no PATCH
    api.index_calendars_from_works(works)

    # ------------------------------------------------------------
    # AQUI É O PONTO DE TROCA DO FILTRO
    # ------------------------------------------------------------
    # (A) Como está hoje: filtra por nome contendo "A CADA 1H"
    print("\n🔍 Filtrando trabalhos com 'TESTE'...")
    test_works = api.filter_test_works(works)

    # (B) Alternativa configurável (EXEMPLO):
    #     Suponha que você queira buscar por "FUNCIONÁRIA" em campos relacionados
    #     à pessoa responsável. Troque a chamada acima por esta:
    #
    # test_works = api.filter_works_by_field_contains(
    #     works,
    #     field_candidates=["employee_name", "assignee_name", "responsible_name", "name"],  # ajuste os nomes de campo reais
    #     term="FUNCIONÁRIA"
    # )
    #
    # Observação: os nomes de campo (employee_name, assignee_name etc.) dependem do payload
    # real da API. Para descobrir, imprima alguns works e veja quais chaves existem.

    if not test_works:
        print("ℹ️ Nenhum trabalho com 'TESTE' encontrado.")
        return

    print("\n🛠 Aplicando atualizações...")
    api.process_test_works(test_works)

    print("\n✅ Concluído.")


if __name__ == "__main__":
    main()
