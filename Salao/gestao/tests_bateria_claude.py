"""
tests_bateria_claude.py — bateria extra de caça a bugs (2026-07-11).

Foco em pontos que a suíte principal (gestao/tests.py) não cobre:
autorização de profissional desligada, regras de transição com o relógio,
robustez do serviço financeiro e consistência do celular entre cadastros.
"""

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    Agendamento, ClienteProfile, Funcionario, JornadaTrabalho,
    Produto, Servico, TransacaoFinanceira,
)
from .services.agendaService import marcar_no_show
from .services.estoqueService import ajustar_estoque
from .services.financeiroService import lancar_transacao

Usuario = get_user_model()


def _criar_cliente(email='cliente@x.com', celular='11999990000'):
    user = Usuario.objects.create_user(
        username=email, email=email, password='senha123',
        first_name='Cli', last_name='Ente', celular=celular,
    )
    profile = ClienteProfile.objects.create(usuario=user)
    return user, profile


def _criar_funcionaria(email='pro@x.com', ativa=True):
    user = Usuario.objects.create_user(
        username=email, email=email, password='senha123',
        first_name='Pro', last_name='Fissional',
    )
    funcionaria = Funcionario.objects.create(
        usuario=user, especializacao='Manicure', esta_ativo=ativa,
    )
    return user, funcionaria


def _jornada_semana_toda(funcionaria):
    for dia in range(7):
        JornadaTrabalho.objects.create(
            funcionario=funcionaria, dia_da_semana=dia,
            hora_inicio='08:00', hora_fim='20:00',
        )


def _agendamento(cliente_profile, funcionaria, servico, inicio, status='PENDENTE'):
    return Agendamento.objects.create(
        cliente=cliente_profile,
        profissional=funcionaria,
        servico=servico,
        data_hora_inicio=inicio,
        data_hora_fim=inicio + timedelta(minutes=servico.duracao_minutos),
        valor_cobrado=servico.preco,
        status=status,
    )


class _Cenario(TestCase):
    def setUp(self):
        self.cliente_user, self.cliente = _criar_cliente()
        self.pro_user, self.pro = _criar_funcionaria()
        _jornada_semana_toda(self.pro)
        self.servico = Servico.objects.create(
            nome='Esmaltação', descricao='x', duracao_minutos=60, preco=70,
        )
        self.amanha_10h = (
            timezone.localtime(timezone.now()) + timedelta(days=1)
        ).replace(hour=10, minute=0, second=0, microsecond=0)


# ── Autorização: profissional DESLIGADA não deve operar o painel ─────────────
class PainelProfissionalDesligadaTests(_Cenario):
    def test_desligada_nao_acessa_painel(self):
        """esta_ativo=False deve fechar o painel da equipe: a semântica de
        "desligar" é tirar a pessoa da operação, não só das novas reservas."""
        self.pro.esta_ativo = False
        self.pro.save()
        self.client.force_login(self.pro_user)

        resposta = self.client.get(reverse('dashboard_funcionario'))
        self.assertEqual(
            resposta.status_code, 302,
            'Profissional desligada continua com acesso ao painel da equipe!',
        )

    def test_desligada_nao_gerencia_agendamento(self):
        ag = _agendamento(self.cliente, self.pro, self.servico, self.amanha_10h)
        self.pro.esta_ativo = False
        self.pro.save()
        self.client.force_login(self.pro_user)

        self.client.post(
            reverse('gerenciar_meu_agendamento', args=[ag.id]),
            {'acao': 'confirmar'},
        )
        ag.refresh_from_db()
        self.assertEqual(
            ag.status, 'PENDENTE',
            'Profissional desligada conseguiu alterar um agendamento!',
        )

    def test_ativa_acessa_painel(self):
        self.client.force_login(self.pro_user)
        resposta = self.client.get(reverse('dashboard_funcionario'))
        self.assertEqual(resposta.status_code, 200)


# ── Regra de negócio: NO_SHOW só depois do horário marcado ───────────────────
class NoShowAntesDaHoraTests(_Cenario):
    def test_no_show_de_agendamento_futuro_e_bloqueado(self):
        """"Não compareceu" de um horário que nem chegou não faz sentido e
        cancelaria na prática a reserva da cliente sem cancelamento formal."""
        ag = _agendamento(self.cliente, self.pro, self.servico, self.amanha_10h)
        with self.assertRaises(ValidationError):
            marcar_no_show(ag.id)

    def test_no_show_apos_o_inicio_permitido(self):
        inicio = timezone.now() - timedelta(hours=1)
        ag = _agendamento(self.cliente, self.pro, self.servico, inicio)
        marcar_no_show(ag.id)
        ag.refresh_from_db()
        self.assertEqual(ag.status, 'NO_SHOW')


# ── Robustez do caixa: valores NaN/infinito não podem virar 500 ──────────────
class LancarTransacaoRobustezTests(TestCase):
    def test_nan_rejeitado_com_mensagem_amigavel(self):
        with self.assertRaises(ValidationError):
            lancar_transacao('ENTRADA', 'nan', 'teste')
        self.assertEqual(TransacaoFinanceira.objects.count(), 0)

    def test_infinito_rejeitado_com_mensagem_amigavel(self):
        with self.assertRaises(ValidationError):
            lancar_transacao('ENTRADA', 'inf', 'teste')
        self.assertEqual(TransacaoFinanceira.objects.count(), 0)

    def test_virgula_de_decimal_brasileiro_aceita(self):
        transacao = lancar_transacao('SAIDA', '150,50', 'Aluguel')
        self.assertEqual(str(transacao.valor), '150.50')


# ── Consistência do celular entre cadastro de cliente e de profissional ──────
class CelularFuncionarioTests(_Cenario):
    def setUp(self):
        super().setUp()
        self.dona = Usuario.objects.create_user(
            username='dona', email='dona@x.com', password='senha123',
            is_staff=True,
        )
        self.client.force_login(self.dona)

    def _post_add_funcionario(self, email, celular):
        return self.client.post(reverse('dashboard_admin'), {
            'add_funcionario': '1',
            'first_name': 'Nova',
            'last_name': 'Profissional',
            'email': email,
            'celular': celular,
            'especializacao': 'Nail designer',
            'esta_ativo': 'on',
        })

    def test_celular_e_normalizado_para_digitos(self):
        """O cadastro de cliente guarda só dígitos; o de profissional precisa
        fazer o mesmo, senão o unique do banco não enxerga duplicatas."""
        self._post_add_funcionario('nova@x.com', '(21) 98888-7777')
        usuario = Usuario.objects.get(email='nova@x.com')
        self.assertEqual(
            usuario.celular, '21988887777',
            f'Celular gravado com formatação: {usuario.celular!r}',
        )

    def test_celular_ja_usado_por_cliente_e_recusado(self):
        """O mesmo número real formatado diferente não pode virar 2 contas.
        (O cliente do cenário usa 11999990000.)"""
        self._post_add_funcionario('nova@x.com', '(11) 99999-0000')
        self.assertFalse(
            Usuario.objects.filter(email='nova@x.com').exists(),
            'Mesmo celular do cliente passou, só porque estava formatado!',
        )

    def test_email_igual_a_username_legado_tem_mensagem_certa(self):
        """Conta legada com username = e-mail alheio: a mensagem deve falar de
        E-MAIL em uso, não de celular (mensagem enganosa confunde a dona)."""
        Usuario.objects.create_user(
            username='maria@salao.com', email='outro@email.com',
            password='x', first_name='Legada', last_name='Conta',
        )
        resposta = self._post_add_funcionario('maria@salao.com', '21977776666')
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertFalse(
            Usuario.objects.filter(email='maria@salao.com').exists()
        )
        self.assertTrue(
            any('e-mail' in m.lower() for m in mensagens),
            f'Mensagem não fala do e-mail em conflito: {mensagens}',
        )


# ── Comportamentos sem teste na suíte principal ───────────────────────────────
class AjustarEstoqueTests(TestCase):
    def setUp(self):
        self.produto = Produto.objects.create(
            nome='Esmalte', descricao='x', preco=20,
            quantidade_estoque=5, estoque_minimo=2,
        )

    def test_baixa_ate_zero_funciona(self):
        produto = ajustar_estoque(self.produto.id, -5)
        self.assertEqual(produto.quantidade_estoque, 0)

    def test_baixa_alem_do_estoque_e_recusada(self):
        with self.assertRaises(ValidationError):
            ajustar_estoque(self.produto.id, -6)
        self.produto.refresh_from_db()
        self.assertEqual(self.produto.quantidade_estoque, 5)

    def test_produto_inexistente(self):
        with self.assertRaises(ValidationError):
            ajustar_estoque(9999, 1)


class ApiHorariosRobustezTests(_Cenario):
    def test_ids_nao_numericos_dao_400(self):
        self.client.force_login(self.cliente_user)
        resposta = self.client.get(
            reverse('api_horarios_disponiveis'),
            {'profissional_id': 'abc', 'servico_id': '1'},
        )
        self.assertEqual(resposta.status_code, 400)

    def test_slots_de_hoje_nao_incluem_horario_passado(self):
        self.client.force_login(self.cliente_user)
        resposta = self.client.get(
            reverse('api_horarios_disponiveis'),
            {'profissional_id': self.pro.id, 'servico_id': self.servico.id},
        )
        agora_local = timezone.localtime(timezone.now())
        for dia in resposta.json()['dias']:
            if dia['data'] == agora_local.date().isoformat():
                for h in dia['horarios']:
                    self.assertGreater(
                        h['hora'], agora_local.strftime('%H:%M'),
                        f'Slot no passado oferecido: {h["hora"]}',
                    )


class PainelProfissionalConteudoTests(_Cenario):
    def test_agenda_do_painel_so_mostra_a_propria(self):
        outro_user, outra_pro = _criar_funcionaria(email='outra@x.com')
        hoje_15h = timezone.localtime(timezone.now()).replace(
            hour=15, minute=0, second=0, microsecond=0
        )
        meu = _agendamento(self.cliente, self.pro, self.servico, hoje_15h)
        cliente2_user, cliente2 = _criar_cliente('c2@x.com', '11988887777')
        alheio = _agendamento(cliente2, outra_pro, self.servico, hoje_15h)

        self.client.force_login(self.pro_user)
        resposta = self.client.get(reverse('dashboard_funcionario'))
        agenda = list(resposta.context['agenda_do_dia'])
        self.assertIn(meu, agenda)
        self.assertNotIn(alheio, agenda)


class RemoverJornadaTests(_Cenario):
    def setUp(self):
        super().setUp()
        self.dona = Usuario.objects.create_user(
            username='dona', email='dona@x.com', password='senha123',
            is_staff=True,
        )

    def test_get_nao_remove(self):
        jornada = JornadaTrabalho.objects.filter(funcionario=self.pro).first()
        self.client.force_login(self.dona)
        self.client.get(reverse('remover_jornada', args=[jornada.id]))
        self.assertTrue(JornadaTrabalho.objects.filter(id=jornada.id).exists())

    def test_post_remove(self):
        jornada = JornadaTrabalho.objects.filter(funcionario=self.pro).first()
        self.client.force_login(self.dona)
        self.client.post(reverse('remover_jornada', args=[jornada.id]))
        self.assertFalse(JornadaTrabalho.objects.filter(id=jornada.id).exists())

    def test_jornada_inexistente_mostra_erro(self):
        self.client.force_login(self.dona)
        resposta = self.client.post(
            reverse('remover_jornada', args=[9999]), follow=True
        )
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('não encontrada' in m for m in mensagens))


# ── Cobertura: ramos de erro e telas sem nenhum teste ─────────────────────────
class AgendarSemPerfilTests(_Cenario):
    def test_staff_e_redirecionada_ao_painel(self):
        dona = Usuario.objects.create_user(
            username='dona', email='dona@x.com', password='s', is_staff=True,
        )
        self.client.force_login(dona)
        resposta = self.client.get(reverse('criar_agendamento'))
        self.assertRedirects(resposta, reverse('dashboard_admin'))

    def test_usuario_sem_perfil_vai_para_home_com_erro(self):
        avulso = Usuario.objects.create_user(
            username='avulso', email='avulso@x.com', password='s',
        )
        self.client.force_login(avulso)
        resposta = self.client.get(reverse('criar_agendamento'), follow=True)
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('perfil de cliente' in m for m in mensagens))

    def test_post_incompleto_mostra_erro(self):
        self.client.force_login(self.cliente_user)
        resposta = self.client.post(
            reverse('criar_agendamento'), {'profissionalId': self.pro.id},
            follow=True,
        )
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('obrigatórios' in m for m in mensagens))

    def test_post_com_conflito_mostra_erro_do_service(self):
        _agendamento(self.cliente, self.pro, self.servico, self.amanha_10h)
        self.client.force_login(self.cliente_user)
        resposta = self.client.post(reverse('criar_agendamento'), {
            'profissionalId': self.pro.id,
            'servicoId': self.servico.id,
            'hora_de_inicio': self.amanha_10h.strftime('%Y-%m-%dT%H:%M'),
        }, follow=True)
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('já possui um agendamento' in m for m in mensagens))


class ApiHorariosErroInternoTests(_Cenario):
    def test_excecao_interna_vira_500_json(self):
        self.client.force_login(self.cliente_user)
        with patch(
            'gestao.Controller.agendaController.gerar_horarios_disponiveis',
            side_effect=Exception('boom'),
        ):
            resposta = self.client.get(
                reverse('api_horarios_disponiveis'),
                {'profissional_id': '1', 'servico_id': '1'},
            )
        self.assertEqual(resposta.status_code, 500)
        self.assertFalse(resposta.json()['success'])


class CadastroInvalidoTests(TestCase):
    def test_erros_mostram_o_label_do_campo(self):
        resposta = self.client.post(reverse('cadastro_cliente'), {
            'first_name': 'Ana', 'last_name': 'Silva',
            'email': 'ana@x.com', 'celular': '11999990000',
            'password1': '123', 'password2': '123',
        }, follow=True)
        mensagens = [str(m) for m in resposta.context['messages']]
        # O Django pendura o erro de senha curta no campo de confirmação;
        # o que importa é sair o LABEL ("Confirme a senha"), não "password2".
        self.assertTrue(
            any(m.startswith('Confirme a senha:') for m in mensagens), mensagens
        )
        self.assertFalse(any('password' in m for m in mensagens), mensagens)


class DashboardClienteSemPerfilTests(TestCase):
    def setUp(self):
        self.avulso = Usuario.objects.create_user(
            username='avulso', email='avulso@x.com', password='s',
        )
        self.client.force_login(self.avulso)

    def test_meus_agendamentos_redireciona(self):
        resposta = self.client.get(reverse('dashboard_cliente'), follow=True)
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('perfil de cliente' in m for m in mensagens))

    def test_cancelar_redireciona(self):
        resposta = self.client.post(
            reverse('cancelar_agendamento', args=[1]), follow=True
        )
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('Perfil de cliente' in m for m in mensagens))


class CancelarClienteRamosTests(_Cenario):
    def test_cliente_cancela_o_proprio_com_sucesso(self):
        ag = _agendamento(self.cliente, self.pro, self.servico, self.amanha_10h)
        self.client.force_login(self.cliente_user)
        resposta = self.client.post(
            reverse('cancelar_agendamento', args=[ag.id]), follow=True
        )
        ag.refresh_from_db()
        self.assertEqual(ag.status, 'CANCELADO')
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertIn('Agendamento cancelado com sucesso.', mensagens)

    def test_get_nao_cancela(self):
        ag = _agendamento(self.cliente, self.pro, self.servico, self.amanha_10h)
        self.client.force_login(self.cliente_user)
        self.client.get(reverse('cancelar_agendamento', args=[ag.id]))
        ag.refresh_from_db()
        self.assertEqual(ag.status, 'PENDENTE')

    def test_cancelar_concluido_mostra_erro(self):
        ag = _agendamento(
            self.cliente, self.pro, self.servico, self.amanha_10h,
            status='CONCLUIDO',
        )
        self.client.force_login(self.cliente_user)
        resposta = self.client.post(
            reverse('cancelar_agendamento', args=[ag.id]), follow=True
        )
        ag.refresh_from_db()
        self.assertEqual(ag.status, 'CONCLUIDO')
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('não pode ser cancelado' in m for m in mensagens))


class DashboardAdminFormsInvalidosTests(TestCase):
    def setUp(self):
        self.dona = Usuario.objects.create_user(
            username='dona', email='dona@x.com', password='s', is_staff=True,
        )
        self.client.force_login(self.dona)

    def _mensagens(self, resposta):
        return [str(m) for m in resposta.context['messages']]

    def test_servico_invalido(self):
        resposta = self.client.post(
            reverse('dashboard_admin'), {'add_servico': '1', 'nome': ''}
        )
        self.assertTrue(any('serviço' in m.lower() for m in self._mensagens(resposta)))

    def test_funcionario_invalido(self):
        resposta = self.client.post(
            reverse('dashboard_admin'), {'add_funcionario': '1', 'email': 'x'}
        )
        self.assertTrue(any('profissional' in m.lower() for m in self._mensagens(resposta)))

    def test_produto_invalido(self):
        resposta = self.client.post(
            reverse('dashboard_admin'), {'add_produto': '1', 'nome': ''}
        )
        self.assertTrue(any('produto' in m.lower() for m in self._mensagens(resposta)))

    def test_transacao_form_invalido(self):
        resposta = self.client.post(
            reverse('dashboard_admin'), {'add_transacao': '1', 'valor': ''}
        )
        self.assertTrue(any('lançamento' in m.lower() for m in self._mensagens(resposta)))

    def test_transacao_erro_do_service_aparece_na_tela(self):
        with patch(
            'gestao.Controller.dashboardController.lancar_transacao',
            side_effect=ValidationError('Valor recusado pelo caixa.'),
        ):
            resposta = self.client.post(reverse('dashboard_admin'), {
                'add_transacao': '1', 'tipo': 'SAIDA',
                'valor': '10.00', 'descricao': 'teste',
            })
        self.assertIn(
            'Valor recusado pelo caixa.', self._mensagens(resposta),
        )

    def test_ajuste_de_estoque_via_get_nao_age(self):
        produto = Produto.objects.create(
            nome='Base', descricao='x', preco=10,
            quantidade_estoque=1, estoque_minimo=1,
        )
        resposta = self.client.get(reverse('ajustar_estoque', args=[produto.id]))
        self.assertEqual(resposta.status_code, 302)
        produto.refresh_from_db()
        self.assertEqual(produto.quantidade_estoque, 1)

    def test_ajuste_de_estoque_nao_numerico(self):
        produto = Produto.objects.create(
            nome='Base', descricao='x', preco=10,
            quantidade_estoque=1, estoque_minimo=1,
        )
        resposta = self.client.post(
            reverse('ajustar_estoque', args=[produto.id]),
            {'delta': 'abc'}, follow=True,
        )
        self.assertTrue(any('inválido' in m for m in self._mensagens(resposta)))

    def test_ajuste_de_estoque_alem_do_saldo_mostra_erro(self):
        produto = Produto.objects.create(
            nome='Base', descricao='x', preco=10,
            quantidade_estoque=1, estoque_minimo=1,
        )
        resposta = self.client.post(
            reverse('ajustar_estoque', args=[produto.id]),
            {'delta': '-5'}, follow=True,
        )
        self.assertTrue(any('insuficiente' in m for m in self._mensagens(resposta)))


class PainelProfissionalAcoesTests(_Cenario):
    def setUp(self):
        super().setUp()
        self.ag = _agendamento(self.cliente, self.pro, self.servico, self.amanha_10h)
        self.client.force_login(self.pro_user)

    def test_lancamento_no_caixa_pelo_painel(self):
        resposta = self.client.post(reverse('dashboard_funcionario'), {
            'add_transacao': '1', 'tipo': 'ENTRADA',
            'valor': '35.00', 'descricao': 'Venda de óleo',
        }, follow=True)
        self.assertEqual(TransacaoFinanceira.objects.count(), 1)
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('registrado' in m for m in mensagens))

    def test_lancamento_invalido_mostra_erro(self):
        resposta = self.client.post(
            reverse('dashboard_funcionario'),
            {'add_transacao': '1', 'valor': ''},
        )
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('Erro no lançamento' in m for m in mensagens))
        self.assertEqual(TransacaoFinanceira.objects.count(), 0)

    def test_lancamento_erro_do_service_aparece_na_tela(self):
        with patch(
            'gestao.Controller.dashboardController.lancar_transacao',
            side_effect=ValidationError('Caixa fechado.'),
        ):
            resposta = self.client.post(reverse('dashboard_funcionario'), {
                'add_transacao': '1', 'tipo': 'SAIDA',
                'valor': '10.00', 'descricao': 'x',
            })
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertIn('Caixa fechado.', mensagens)

    def test_confirma_o_proprio_agendamento(self):
        self.client.post(
            reverse('gerenciar_meu_agendamento', args=[self.ag.id]),
            {'acao': 'confirmar'},
        )
        self.ag.refresh_from_db()
        self.assertEqual(self.ag.status, 'CONFIRMADO')

    def test_get_redireciona_sem_agir(self):
        self.client.get(reverse('gerenciar_meu_agendamento', args=[self.ag.id]))
        self.ag.refresh_from_db()
        self.assertEqual(self.ag.status, 'PENDENTE')

    def test_acao_invalida_mostra_erro(self):
        resposta = self.client.post(
            reverse('gerenciar_meu_agendamento', args=[self.ag.id]),
            {'acao': 'explodir'}, follow=True,
        )
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('inválida' in m for m in mensagens))

    def test_nao_gerencia_agendamento_de_outra(self):
        outra_user, outra = _criar_funcionaria(email='outra@x.com')
        alheio = _agendamento(self.cliente, outra, self.servico, self.amanha_10h)
        resposta = self.client.post(
            reverse('gerenciar_meu_agendamento', args=[alheio.id]),
            {'acao': 'confirmar'}, follow=True,
        )
        alheio.refresh_from_db()
        self.assertEqual(alheio.status, 'PENDENTE')
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('não encontrado' in m for m in mensagens))

    def test_erro_do_service_aparece_na_tela(self):
        self.ag.status = 'CONCLUIDO'
        self.ag.save(update_fields=['status'])
        resposta = self.client.post(
            reverse('gerenciar_meu_agendamento', args=[self.ag.id]),
            {'acao': 'cancelar'}, follow=True,
        )
        mensagens = [str(m) for m in resposta.context['messages']]
        self.assertTrue(any('não pode ser cancelado' in m for m in mensagens))


class GaleriaTests(TestCase):
    def test_galeria_abre_e_lista_trabalhos(self):
        resposta = self.client.get(reverse('galeria'))
        self.assertEqual(resposta.status_code, 200)
        self.assertTrue(len(resposta.context['trabalhos']) > 0)
        primeiro = resposta.context['trabalhos'][0]
        self.assertIn('imagem', primeiro)
        self.assertIn('categoria_label', primeiro)


class BackendLoginTests(TestCase):
    def setUp(self):
        self.user = Usuario.objects.create_user(
            username='apelido', email='pessoa@x.com', password='senha123',
            celular='11911112222',
        )

    def test_login_por_email(self):
        self.assertTrue(
            self.client.login(username='pessoa@x.com', password='senha123')
        )

    def test_login_por_email_com_senha_errada(self):
        self.assertFalse(
            self.client.login(username='pessoa@x.com', password='errada')
        )

    def test_email_inexistente_nao_loga(self):
        self.assertFalse(
            self.client.login(username='ninguem@x.com', password='qualquer')
        )

    def test_credenciais_vazias_nao_logam(self):
        from gestao.backends import EmailOuUsernameBackend
        backend = EmailOuUsernameBackend()
        self.assertIsNone(backend.authenticate(None, username=None, password=None))


class FormsRamosTests(TestCase):
    def test_funcionario_form_celular_vazio_e_valido(self):
        from .forms import FuncionarioForm
        form = FuncionarioForm({
            'first_name': 'A', 'last_name': 'B', 'email': 'a@b.com',
            'celular': '', 'especializacao': 'Nail',
        })
        self.assertTrue(form.is_valid(), form.errors)

    def test_funcionario_form_celular_curto_e_invalido(self):
        from .forms import FuncionarioForm
        form = FuncionarioForm({
            'first_name': 'A', 'last_name': 'B', 'email': 'a@b.com',
            'celular': '123', 'especializacao': 'Nail',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('celular', form.errors)

    def test_produto_form_preco_negativo_invalido(self):
        from .forms import ProdutoForm
        form = ProdutoForm({
            'nome': 'X', 'descricao': 'd', 'preco': '-1',
            'quantidade_estoque': 1, 'estoque_minimo': 1,
        })
        self.assertFalse(form.is_valid())
        self.assertIn('preco', form.errors)


class ModelsReprTests(_Cenario):
    def test_strs_e_properties(self):
        produto = Produto.objects.create(
            nome='Base', descricao='x', preco=10,
            quantidade_estoque=1, estoque_minimo=5,
        )
        transacao = TransacaoFinanceira.objects.create(
            tipo='ENTRADA', valor=10, descricao='x',
        )
        jornada = JornadaTrabalho.objects.filter(funcionario=self.pro).first()
        ag = _agendamento(self.cliente, self.pro, self.servico, self.amanha_10h)

        self.assertEqual(str(self.servico), 'Esmaltação')
        self.assertEqual(str(produto), 'Base')
        self.assertIn('ENTRADA', str(transacao))
        self.assertIn('Segunda', str(jornada))
        self.assertIn('Esmaltação', str(ag))
        self.assertTrue(produto.abaixo_estoque_minimo)


class ServiceNaoEncontradoTests(TestCase):
    def test_transicoes_com_id_inexistente(self):
        from .services.agendaService import (
            cancelar_agendamento, concluir_agendamento,
            confirmar_agendamento, editar_agendamento,
        )
        for funcao in (
            cancelar_agendamento, confirmar_agendamento,
            concluir_agendamento, marcar_no_show,
        ):
            with self.assertRaises(ValidationError):
                funcao(9999)
        with self.assertRaises(ValidationError):
            editar_agendamento(9999, 1, 1, timezone.now())
