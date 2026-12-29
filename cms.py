from datetime import date
import datetime
from xml.sax.saxutils import escape

import magic
from dominate.tags import div
from dominate.util import raw
from sql import Cast, Table
from sql.operators import Concat, Exists
from werkzeug.wrappers import Response
from trytond import backend
from trytond.exceptions import UserError
from trytond.modules.xgettext import _

from trytond.model import (
    DeactivableMixin, ModelSQL, ModelView, Workflow, fields,
    sequence_ordered, tree)
from trytond.pool import Pool, PoolMeta
from trytond.i18n import gettext, lazy_gettext
from trytond.modules.voyager import slugify
from trytond.modules.voyager.voyager import Component, Endpoint, VoyagerContext
from trytond.pyson import Bool, Eval
from trytond.transaction import Transaction, without_check_access
from trytond.url import http_host

PAGE_STATES = {'readonly': Eval('state') != 'draft'}
PAGE_DEPENDS = ['state']
CHILD_PAGE_STATES = {
    'readonly': Bool(Eval('page')) & (Eval('_parent_page', {}).get('state') != 'draft')
}
CHILD_PAGE_DEPENDS = ['page', '_parent_page.state']
SCHEMA_STATES = {
    'readonly': Bool(Eval('page_state')) & (Eval('page_state') != 'draft')
}
SCHEMA_DEPENDS = ['page_state']
COMMENT_STATES = {'readonly': Eval('state') != 'draft'}
COMMENT_DEPENDS = ['state']

ARTICLE_URI_SYNC_FIELDS = {
        'state', 'title', 'site', 'category', 'main_uri_language',
    }

def _get_valid_component_model_ids():
    pool = Pool()
    Model = pool.get('ir.model')
    model_names = sorted({
        name for name, klass in pool.iterobject()
        if issubclass(klass, ComponentCMS)
    })
    if not model_names:
        return []
    return [model.id for model in Model.search([
        ('name', 'in', model_names),
    ])]


def _get_valid_models_map(records):
    model_ids = _get_valid_component_model_ids()
    return {record.id: model_ids for record in records}


class _LayoutRenderProxy:
    __slots__ = ('_layout', 'content', 'title')

    def __init__(self, layout, content, title):
        self._layout = layout
        self.content = content
        self.title = title

    def __getattr__(self, name):
        return getattr(self._layout, name)


def _render_layout_instance(layout, content, title):
    if layout is None:
        return content.render() if hasattr(content, 'render') else str(content or '')

    try:
        return layout.render(content=content, title=title)
    except TypeError as exc:
        if "unexpected keyword argument 'content'" not in str(exc):
            raise
    try:
        return layout.render(content, title=title)
    except TypeError as exc:
        if "unexpected keyword argument 'title'" not in str(exc):
            raise

    proxy = _LayoutRenderProxy(layout, content, title)
    if hasattr(proxy, 'main'):
        try:
            proxy.main.children = []
        except Exception:
            pass
        try:
            proxy.main.add(content)
        except Exception:
            pass
    return type(layout).render(proxy)


class _PreviewAdapter:

    @staticmethod
    def build(endpoint, values=None):
        return '#'


class _PreviewEndpointArgs(dict):

    def __missing__(self, key):
        return []


class _PreviewCache(dict):

    def set(self, key, value):
        self[key] = value


class _PreviewPlaceholder:

    def __init__(self, **values):
        self.__dict__.update(values)

    def __getattr__(self, name):
        value = self.__dict__.get(name)
        if value is None:
            value = self.__class__()
            self.__dict__[name] = value
        return value

    def __getitem__(self, key):
        return getattr(self, key)

    def __bool__(self):
        return False

    def __iter__(self):
        return iter(())

    def __call__(self, *args, **kwargs):
        return self.__class__()

    def __str__(self):
        return ''

    def __repr__(self):
        return 'PreviewPlaceholder()'


def _build_preview_voyager_context(site):
    return VoyagerContext(
        site=site,
        session=_PreviewPlaceholder(preview=True),
        cache=_PreviewCache(),
        request=_PreviewPlaceholder(preview=True),
        adapter=_PreviewAdapter(),
        endpoint_args=_PreviewEndpointArgs(),
        web_prefix='',
    )


def _get_voyager_context(site=None):
    context = getattr(Transaction(), 'context', {}) or {}
    current = context.get('voyager_context')
    if not current:
        return VoyagerContext(site=site)
    values = {
        key: value for key, value in vars(current).items()
        if key != 'site'
    }
    values['site'] = site or getattr(current, 'site', None)
    return VoyagerContext(**values)


class File(DeactivableMixin, ModelSQL, ModelView):
    __name__ = 'www.file'

    name = fields.Char('Name', required=True, translate=True)
    download = fields.Boolean('Download',
        help='If checked, the file response is sent as an attachment and the'
        ' browser will download it.')
    file = fields.Binary('File', required=True, filename='filename')
    filename = fields.Char('Filename')
    site = fields.Many2One('www.site', 'Site', required=True,
        ondelete='CASCADE')
    uri = fields.Function(
        fields.Many2One('www.uri', 'URI', readonly=True),
        'get_uri')

    @fields.depends('file', 'filename')
    def on_change_file(self):
        if self.filename:
            self.name = self.filename

    @fields.depends('file', 'filename')
    def on_change_filename(self):
        self.on_change_file()

    @classmethod
    def get_uri(cls, files, name):
        pool = Pool()
        URI = pool.get('www.uri')
        result = {}
        for file_ in files:
            file_id = getattr(file_, 'id', None)
            if not file_id:
                result[file_id] = None
                continue
            resource_ref = f'{cls.__name__},{file_id}'
            uris = URI.search([
                    ('resource', '=', resource_ref),
                ], order=[('id', 'ASC')], limit=1)
            result[file_id] = uris[0].id if uris else None
        return result

    @classmethod
    def _uri_from_name(cls, name):
        if not name:
            return None
        base = name.lower().replace('/', '-').replace('\\', '-')
        base = '-'.join(base.split())
        if not base:
            return None
        return f'/{base}'

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._buttons.update({
            'generate_uri': {},
        })

    @classmethod
    def write(cls, files, values, *args):
        values = values.copy()
        super().write(files, values, *args)
        if 'active' in values and not values['active']:
            pool = Pool()
            URI = pool.get('www.uri')
            uris = []
            for file_ in files:
                file_id = getattr(file_, 'id', None)
                if not file_id:
                    continue
                resource_ref = f'{cls.__name__},{file_id}'
                uris.extend(URI.search([
                            ('resource', '=', resource_ref),
                        ]))
            if uris:
                URI.write(uris, {'active': False})

    @classmethod
    @ModelView.button
    def generate_uri(cls, files, sites=None):
        pool = Pool()
        URI = pool.get('www.uri')
        Model = pool.get('ir.model')

        endpoint_model = Model.search(
            [('name', '=', 'www.file.wrapper')],
            limit=1
        )
        if not endpoint_model:
            raise UserError(
                gettext('voyager_cms.msg_file_generate_uri_missing_endpoint')
            )

        endpoint = endpoint_model[0]

        site_ids = {site.id for site in sites} if sites is not None else None
        for file_ in files:
            if site_ids is not None and file_.site and file_.site.id not in site_ids:
                continue
            if not file_.site:
                raise UserError(
                    gettext('voyager_cms.msg_file_generate_uri_missing_site',
                        file=file_.rec_name)
                )

            uri_value = cls._uri_from_name(file_.name)
            if not uri_value:
                continue

            resource_ref = f'{file_.__name__},{file_.id}'
            existing_uris = URI.search([
                    ('resource', '=', resource_ref),
                    ('site', '=', file_.site.id),
                ], order=[('id', 'ASC')])
            uri = existing_uris[0] if existing_uris else None

            values = {
                'resource': resource_ref,
                'site': file_.site.id,
                'uri': uri_value,
                'endpoint': endpoint.id,
                }

            if uri is None:
                uri = URI.create([values])[0]
            else:
                URI.write([uri], values)

            if existing_uris[1:]:
                URI.delete(existing_uris[1:])

            duplicates = URI.search([
                    ('site', '=', file_.site.id),
                    ('uri', '=', uri.uri),
                    ('id', 'not in', [uri.id]),
                ], limit=20)
            if duplicates:
                URI.delete(duplicates)


class Article(DeactivableMixin, Workflow, ModelSQL, ModelView):
    __name__ = 'www.article'
    _rec_name = 'title'

    @classmethod
    def __register__(cls, module_name):
        if backend.TableHandler.table_exist('ir_model_data'):
            model_data = Table('ir_model_data')
            target_model_data = Table('ir_model_data')
            cursor = Transaction().connection.cursor()
            cursor.execute(*model_data.update(
                    [model_data.module], ['voyager_cms'],
                    where=((model_data.module != 'voyager_cms')
                        & (model_data.model == 'ir.model.button')
                        & model_data.fs_id.in_(
                            ('www_article_draft_button',
                                'www_article_generate_uri_button',
                                'www_article_publish_button'))
                        & ~Exists(target_model_data.select(
                            target_model_data.id,
                            where=(target_model_data.module == 'voyager_cms')
                            & (target_model_data.fs_id
                                == model_data.fs_id))))))
        super().__register__(module_name)

    title = fields.Char('Title', required=True, translate=True)
    site = fields.Many2One('www.site', 'Site', required=True,
        ondelete='CASCADE',
        states={'readonly': Eval('state') != 'draft'},
        depends=['state'])
    category = fields.Many2One('www.article.category', 'Category',
        ondelete='SET NULL')
    author = fields.Many2One('www.article.author', 'Author',
        ondelete='SET NULL')
    text = fields.Text('Text', translate=True)
    image = fields.Many2One('www.file', 'Image', ondelete='SET NULL')
    uris = fields.Function(fields.One2Many('www.uri', None, 'URIs'),
        'get_uris', setter='set_uris', searcher='search_uris')
    comments = fields.One2Many('www.comment', 'origin', 'Comments')
    seo_title = fields.Char('SEO Title', translate=True)
    seo_description = fields.Text('SEO Description', translate=True)
    seo_keywords = fields.Char('SEO Keywords', translate=True)
    seo_og_title = fields.Char('Open Graph Title', translate=True)
    seo_og_description = fields.Text('Open Graph Description', translate=True)
    seo_og_image_file = fields.Many2One('www.file', 'Open Graph Image',
        domain=[('site', '=', Eval('site'))])
    available_languages = fields.Function(
        fields.Many2Many('ir.lang', None, None, 'Available Languages'),
        'on_change_with_available_languages')
    main_uri_language = fields.Many2One(
        'ir.lang', 'Main URI Language',
        domain=[('id', 'in', Eval('available_languages', []))],
        states={'readonly': Eval('state') != 'draft'},
        depends=['state', 'site', 'available_languages'])
    origin_article = fields.Many2One(
        'www.article', 'Origin Article', readonly=True, ondelete='SET NULL')
    published_article = fields.Many2One(
        'www.article', 'Published Article', states={'editable': False},
        ondelete='SET NULL')
    state = fields.Selection([
            ('draft', 'Draft'),
            ('published', 'Published'),
            ], 'State', readonly=True, required=True, sort=False)
    published_date = fields.DateTime('Publish Date and Time')

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._transitions |= set((
                ('draft', 'published'),
                ('published', 'draft'),
                ))
        cls._buttons.update({
                'generate_uri': {
                    'depends': [],
                    'icon': 'tryton-forward',
                    },
                'publish': {
                    'invisible': Eval('state') != 'draft',
                    'depends': ['state'],
                    'icon': 'tryton-forward',
                    },
                'draft': {
                    'invisible': Eval('state') == 'draft',
                    'depends': ['state'],
                    'icon': 'tryton-back',
                    },
                })

    @classmethod
    def get_uris(cls, articles, name):
        URI = Pool().get('www.uri')
        result = {}
        for article in articles:
            article_id = getattr(article, 'id', None)
            if not article_id:
                result[article_id] = []
                continue
            resource = f'{cls.__name__},{article_id}'
            result[article_id] = [uri.id for uri in URI.search([
                        ('resource', '=', resource),
                    ], order=[('id', 'ASC')])]
        return result

    @classmethod
    def set_uris(cls, articles, name, value):
        pass

    @classmethod
    def search_uris(cls, name, clause):
        return []

    @staticmethod
    def _uri_slug(value):
        if not value:
            return None
        return slugify(value) or None

    @staticmethod
    def default_state():
        return 'draft'

    @fields.depends('site')
    def on_change_with_available_languages(self, name=None):
        Page = Pool().get('www.page')
        Lang = Pool().get('ir.lang')
        codes = Page._site_lang_codes(self.site)
        return [lang.id for lang in Lang.search([
            ('code', 'in', codes),
        ])]

    @fields.depends('site', 'main_uri_language', 'available_languages')
    def on_change_site(self):
        if (self.main_uri_language
                and self.main_uri_language.id in (
                    self.available_languages or [])):
            return
        if self.site and self.site.main_language:
            self.main_uri_language = self.site.main_language
        else:
            self.main_uri_language = None

    @classmethod
    @ModelView.button
    @Workflow.transition('published')
    def publish(cls, articles):
        now = datetime.datetime.now()
        undated_articles = [
            article for article in articles if not article.published_date]
        for article in articles:
            old_published_articles = cls._find_published_articles_to_replace(
                article)
            if old_published_articles:
                cls._delete_generated_uris(old_published_articles)
                cls.delete(old_published_articles)
        cls.write(articles, {
                'origin_article': None,
                'published_article': None,
                })
        if undated_articles:
            cls.write(undated_articles, {'published_date': now})


    @classmethod
    def _uri_for_language(cls, article, code, state=None):
        state = state or article.state or 'draft'
        prefix = '/draft' if state == 'draft' else ''
        with Transaction().set_context(language=code):
            localized_article = cls(article.id)
            categories = []
            category = localized_article.category
            while category:
                if category.name:
                    categories.append(category.name)
                category = category.parent
            parts = [
                cls._uri_slug(value)
                for value in list(reversed(categories)) + [
                    localized_article.title]
            ]
        parts = [part for part in parts if part]
        if not parts:
            return None
        return f'{prefix}/{code}/' + '/'.join(parts)

    @classmethod
    @ModelView.button
    def generate_uri(cls, articles, sites=None):
        pool = Pool()
        URI = pool.get('www.uri')
        Model = pool.get('ir.model')
        Page = pool.get('www.page')
        endpoint_model = Model.search(
            [('name', '=', 'www.article.wrapper')], limit=1)
        if not endpoint_model:
            raise UserError(
                gettext('voyager_cms.msg_page_generate_uri_missing_endpoint'))
        endpoint = endpoint_model[0]
        Lang = pool.get('ir.lang')

        site_ids = {site.id for site in sites} if sites is not None else None
        for article in articles:
            if site_ids is not None and article.site and article.site.id not in site_ids:
                continue
            if not article.site:
                raise UserError(
                    gettext('voyager_cms.msg_page_generate_uri_missing_site',
                        page=article.rec_name))
            languages = Page._site_lang_codes(article.site)
            resource = f'{article.__name__},{article.id}'
            existing = {
                uri.language.code: uri
                for uri in URI.search([
                    ('resource', '=', resource),
                    ('site', '=', article.site.id),
                    ])
                if uri.language and uri.language.code
            }
            new_uris = []
            for code in languages:
                language = Lang.search([('code', '=', code)], limit=1)
                if not language:
                    continue
                uri = existing.pop(code, None)
                uri_value = cls._uri_for_language(article, code)
                if uri and uri.uri:
                    uri_value = Page._sync_uri_state_prefix(
                        uri.uri, article.state or 'draft')
                if not uri_value:
                    continue
                values = {
                    'resource': resource,
                    'site': article.site.id,
                    'uri': uri_value,
                    'language': language[0].id,
                    'endpoint': endpoint.id,
                }
                if uri:
                    URI.write([uri], values)
                else:
                    uri = URI.create([values])[0]
                new_uris.append(uri)
            if existing:
                URI.delete(list(existing.values()))
            if not new_uris:
                continue

            selected_code = (
                article.main_uri_language.code
                if article.main_uri_language
                and article.main_uri_language.code in languages
                else None)
            main_uri = next(
                (uri for uri in new_uris
                    if selected_code and uri.language.code == selected_code),
                new_uris[0])
            URI.write(new_uris, {'main_uri': None})
            others = [uri for uri in new_uris if uri.id != main_uri.id]
            if others:
                URI.write(others, {'main_uri': main_uri.id})
            if (not article.main_uri_language
                    or article.main_uri_language.id != main_uri.language.id):
                # Do not call Article.write here: its URI synchronization hook
                # would recursively invoke generate_uri.
                with without_check_access():
                    super().write([article], {
                        'main_uri_language': main_uri.language.id,
                        })

            new_ids = [uri.id for uri in new_uris]
            duplicates = URI.search([
                ('site', '=', article.site.id),
                ('uri', 'in', [uri.uri for uri in new_uris]),
                ('id', 'not in', new_ids),
                ])
            if duplicates:
                URI.delete(duplicates)

    @classmethod
    def _delete_generated_uris(cls, articles):
        if not articles:
            return
        URI = Pool().get('www.uri')
        resources = [f'{article.__name__},{article.id}'
            for article in articles if article.id]
        if resources:
            uris = URI.search([('resource', 'in', resources)])
            if uris:
                URI.delete(uris)

    @classmethod
    def _snapshot_uris(cls, article):
        if not getattr(article, 'id', None):
            return []
        URI = Pool().get('www.uri')
        resource = f'{article.__name__},{article.id}'
        snapshot = []
        for uri in URI.search([('resource', '=', resource)],
                order=[('id', 'ASC')]):
            snapshot.append({
                'id': uri.id,
                'uri': uri.uri,
                'site': uri.site.id if uri.site else None,
                'language': uri.language.id if uri.language else None,
                'endpoint': uri.endpoint.id if uri.endpoint else None,
                'main_uri': uri.main_uri.id if uri.main_uri else None,
                })
        return snapshot

    @classmethod
    def _restore_uris(cls, article, snapshot):
        if not snapshot:
            return
        URI = Pool().get('www.uri')
        cls._delete_generated_uris([article])
        resource = f'{article.__name__},{article.id}'
        created_by_old_id = {}
        main_links = []
        for row in snapshot:
            created = URI.create([{
                'resource': resource,
                'uri': row['uri'],
                'site': row['site'],
                'language': row['language'],
                'endpoint': row['endpoint'],
                }])[0]
            created_by_old_id[row['id']] = created
            if row['main_uri']:
                main_links.append((created, row['main_uri']))
        for created, old_main_id in main_links:
            main_uri = created_by_old_id.get(old_main_id)
            if main_uri:
                URI.write([created], {'main_uri': main_uri.id})

    @classmethod
    def _find_published_articles_to_replace(cls, article):
        if article.published_article:
            return [article.published_article]
        if not getattr(article, 'id', None) or not article.site:
            return []
        published = cls.search([
            ('origin_article', '=', article.id),
            ('state', '=', 'published'),
            ])
        if published:
            return published
        Page = Pool().get('www.page')
        target_uris = [
            cls._uri_for_language(article, code, state='published')
            for code in Page._site_lang_codes(article.site)
        ]
        target_uris = [uri for uri in target_uris if uri]
        if not target_uris:
            return []
        URI = Pool().get('www.uri')
        resource = f'{article.__name__},{article.id}'
        uris = URI.search([
            ('site', '=', article.site.id),
            ('resource', '!=', resource),
            ('uri', 'in', target_uris),
            ])
        ids = set()
        for uri in uris:
            resource = uri.resource
            if isinstance(resource, str):
                if resource.startswith(f'{cls.__name__},'):
                    try:
                        ids.add(int(resource.split(',', 1)[1]))
                    except (TypeError, ValueError):
                        continue
            else:
                try:
                    model_name, record_id = resource
                except Exception:
                    continue
                if model_name == cls.__name__:
                    ids.add(record_id)
        return cls.search([
            ('id', 'in', list(ids)),
            ('state', '=', 'published'),
            ]) if ids else []

    @classmethod
    def _freeze_published_copy(cls, article):
        if article.origin_article and article.origin_article.state == 'draft':
            return article
        old_published = cls._find_published_articles_to_replace(article)
        if old_published:
            cls._delete_generated_uris(old_published)
            cls.delete(old_published)
        published, = cls.copy([article], default={
            'state': 'published',
            'origin_article': article.id,
            'published_article': None,
            })
        cls.generate_uri([published])
        cls.write([article], {'published_article': published.id})
        return published

    @classmethod
    def delete(cls, articles):
        Comment = Pool().get('www.comment')
        comments = Comment.search([
            ('origin', 'in', [str(article) for article in articles]),
            ])
        Comment.delete(comments)
        cls._delete_generated_uris(articles)
        super().delete(articles)

    @classmethod
    def write(cls, articles, values, *args):
        values = values.copy()
        if ARTICLE_URI_SYNC_FIELDS.intersection(values):
            Page = Pool().get('www.page')
            Lang = Pool().get('ir.lang')
            for article in articles:
                site = article.site
                if not site:
                    continue
                codes = Page._site_lang_codes(site)
                current = article.main_uri_language
                if current and current.code not in codes:
                    replacement = (
                        site.main_language
                        if site.main_language
                        and site.main_language.code in codes
                        else None)
                    if not replacement:
                        languages = Lang.search(
                            [('code', 'in', codes)],
                            order=[('id', 'ASC')],
                            limit=1)
                        replacement = languages[0] if languages else None
                    if replacement:
                        with without_check_access():
                            super().write([article], {
                                'main_uri_language': replacement.id,
                                })
                        article.main_uri_language = replacement
        super().write(articles, values, *args)
        actions = iter((articles, values) + args)
        for records, changes in zip(actions, actions):
            if 'active' not in changes:
                continue
            # Follow both directions, including inactive copies when restoring.
            with Transaction().set_context(active_test=False):
                related = set(records)
                pending = set(records)
                while pending:
                    ids = [record.id for record in pending]
                    linked = cls.search(['OR',
                        ('origin_article', 'in', ids),
                        ('published_article', 'in', ids),
                        ])
                    linked = set(linked)
                    for record in pending:
                        if record.origin_article:
                            linked.add(record.origin_article)
                        if record.published_article:
                            linked.add(record.published_article)
                    pending = linked - related
                    related.update(pending)
                super().write(list(related), {'active': changes['active']})
                URI = Pool().get('www.uri')
                uris = URI.search([
                    ('resource', 'in', [str(record) for record in related]),
                    ])
                if uris:
                    URI.write(uris, {'active': changes['active']})
        if ARTICLE_URI_SYNC_FIELDS.intersection(values):
            cls.generate_uri(articles)

    @classmethod
    @ModelView.button
    @Workflow.transition('draft')
    def draft(cls, articles):
        for article in articles:
            uri_snapshot = cls._snapshot_uris(article)
            if article.state != 'draft':
                cls.write([article], {'state': 'draft'})
                try:
                    article.state = 'draft'
                except Exception:
                    pass
            published = cls._freeze_published_copy(article)
            cls._restore_uris(published, uri_snapshot)


class ArticleAuthor(DeactivableMixin, ModelSQL, ModelView):
    __name__ = 'www.article.author'

    name = fields.Char('Name', required=True)


class ArticleCategory(tree(separator=' / '), ModelSQL, ModelView):
    __name__ = 'www.article.category'

    name = fields.Char('Name', required=True, translate=True)
    parent = fields.Many2One('www.article.category', 'Parent',
        ondelete='SET NULL')
    childs = fields.One2Many('www.article.category', 'parent', 'Childs')


class Comment(Workflow, ModelSQL, ModelView):
    __name__ = 'www.comment'

    origin = fields.Reference('Origin', selection='get_resources',
        required=True, states=COMMENT_STATES, depends=COMMENT_DEPENDS)
    text = fields.Text('Text', required=True,
        states=COMMENT_STATES, depends=COMMENT_DEPENDS)
    user = fields.Many2One('web.user', 'User', ondelete='SET NULL',
        states=COMMENT_STATES, depends=COMMENT_DEPENDS)
    in_reply_to = fields.Many2One('www.comment', 'In Reply To',
        domain=[
            ('origin', '=', Eval('origin', -1)),
            ],
        depends=['origin'] + COMMENT_DEPENDS, ondelete='SET NULL',
        states=COMMENT_STATES)
    state = fields.Selection([
            ('draft', 'Draft'),
            ('approved', 'Approved'),
            ('not_approved', 'Not Approved'),
            ], 'State', readonly=True, required=True, sort=False)

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._transitions |= set((
                ('draft', 'approved'),
                ('draft', 'not_approved'),
                ('approved', 'draft'),
                ('not_approved', 'draft'),
                ))
        cls._buttons.update({
            'approve': {
                'invisible': Eval('state') != 'draft',
                'depends': ['state'],
                'icon': 'tryton-forward',
                },
            'not_approve': {
                'invisible': Eval('state') != 'draft',
                'depends': ['state'],
                'icon': 'tryton-cancel',
                },
            'draft': {
                'invisible': Eval('state') == 'draft',
                'depends': ['state'],
                'icon': 'tryton-back',
                },
        })

    @staticmethod
    def default_state():
        return 'draft'

    @classmethod
    def _get_resources(cls):
        return ['www.article']

    @classmethod
    def get_resources(cls):
        Model = Pool().get('ir.model')
        models = Model.search([('name', 'in', cls._get_resources())])
        return [(None, '')] + [
            (model.name, model.string)
            for model in models
        ]

    @classmethod
    @ModelView.button
    @Workflow.transition('approved')
    def approve(cls, comments):
        pass

    @classmethod
    @ModelView.button
    @Workflow.transition('not_approved')
    def not_approve(cls, comments):
        pass

    @classmethod
    @ModelView.button
    @Workflow.transition('draft')
    def draft(cls, comments):
        pass

    def get_rec_name(self, name):
        parts = []
        if self.user:
            parts.append(self.user.rec_name)
        if self.state:
            field = type(self).state
            parts.append(field.translated().__get__(self, type(self)))
        return ' — '.join(parts) or super().get_rec_name(name)

    @classmethod
    def search_rec_name(cls, name, clause):
        return [('user.rec_name', *clause[1:])]


class Page(Workflow, ModelSQL, ModelView):
    __name__ = 'www.page'

    name = fields.Char('Name', required=True, translate=True,
        states=PAGE_STATES, depends=PAGE_DEPENDS)
    site = fields.Many2One('www.site', 'Site', required=True,
        ondelete='CASCADE',
        states=PAGE_STATES, depends=PAGE_DEPENDS)
    available_languages = fields.Function(
        fields.Many2Many('ir.lang', None, None, 'Available Languages'),
        'on_change_with_available_languages')
    main_uri_language = fields.Many2One(
        'ir.lang', 'Idioma',
        domain=[('id', 'in', Eval('available_languages'))],
        states=PAGE_STATES, depends=PAGE_DEPENDS + ['site', 'available_languages'])
    # links a published page back to its draft
    origin_page = fields.Many2One(
        'www.page', 'Origin Page', readonly=True, ondelete='SET NULL')
    # links a draft page to its current published copy
    published_page = fields.Many2One(
        'www.page', 'Published Page', states={'editable': False},
        ondelete='SET NULL')
    # current workflow state of the page
    state = fields.Selection([
            ('draft', 'Draft'),
            ('published', 'Published'),
            ], 'State', readonly=True, required=True, sort=False)
    uris = fields.Function(
        fields.One2Many('www.uri', None, 'URIs',
            states=PAGE_STATES, depends=PAGE_DEPENDS),
        'get_uris', setter='set_uris')
    seo_title = fields.Char('SEO Title', translate=True,
        states=PAGE_STATES, depends=PAGE_DEPENDS)
    seo_description = fields.Text('SEO Description', translate=True,
        states=PAGE_STATES, depends=PAGE_DEPENDS)
    seo_keywords = fields.Char('SEO Keywords', translate=True,
        states=PAGE_STATES, depends=PAGE_DEPENDS)
    seo_og_title = fields.Char('Open Graph Title', translate=True,
        states=PAGE_STATES, depends=PAGE_DEPENDS)
    seo_og_description = fields.Text('Open Graph Description', translate=True,
        states=PAGE_STATES, depends=PAGE_DEPENDS)
    seo_og_image_file = fields.Many2One('www.file', 'Open Graph Image',
        domain=[('site', '=', Eval('site'))],
        states=PAGE_STATES, depends=PAGE_DEPENDS + ['site'])
    element = fields.One2Many(
        'www.element', 'page', 'Elements',
        order=[('sequence', 'ASC')],
        states=PAGE_STATES, depends=PAGE_DEPENDS,
    )
    preview = fields.Function(
        fields.Binary('Page Preview', filename='preview_filename'),
        'get_preview')
    preview_filename = fields.Function(
        fields.Char('Preview Filename', readonly=True),
        'get_preview_filename')

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._transitions |= set((
                ('draft', 'published'),
                ('published', 'draft'),
                ))
        cls._buttons.update({
            'generate_uri': {},
            'publish': {
                'invisible': Eval('state') != 'draft',
                'depends': ['state'],
                'icon': 'tryton-forward',
                },
            'draft': {
                'invisible': Eval('state') != 'published',
                'depends': ['state'],
                'icon': 'tryton-back',
                },
        })

    @staticmethod
    def default_state():
        return 'draft'

    @fields.depends('site')
    def on_change_with_available_languages(self, name=None):
        pool = Pool()
        Lang = pool.get('ir.lang')
        codes = self._site_lang_codes(self.site)
        return [l.id for l in Lang.search([('code', 'in', codes)])]

    @fields.depends('site', 'main_uri_language', 'available_languages')
    def on_change_site(self):
        if self.main_uri_language and self.main_uri_language.id in (
                self.available_languages or []):
            return
        if self.site and self.site.main_language:
            self.main_uri_language = self.site.main_language
        else:
            self.main_uri_language = None

    @classmethod
    def get_uris(cls, pages, name):
        pool = Pool()
        URI = pool.get('www.uri')
        result = {}
        for page in pages:
            page_id = getattr(page, 'id', None)
            if not page_id:
                result[page_id] = []
                continue
            resource_ref = f'{cls.__name__},{page_id}'
            result[page_id] = [
                uri.id for uri in URI.search([
                        ('resource', '=', resource_ref),
                        ], order=[('id', 'ASC')])
            ]
        return result

    @classmethod
    def set_uris(cls, pages, name, value):
        """
        Compatibility setter.

        `uris` is computed from `www.uri` (resource = "www.page,<id>").
        Some clients (including the Tryton client when editing embedded lines)
        still send One2Many commands for this field when saving a page. In that
        case we must forward the changes to `www.uri` instead of ignoring them,
        otherwise the UI appears to "revert" the changes after save.
        """
        if not value:
            return

        pool = Pool()
        URI = pool.get('www.uri')

        for page in pages:
            page_id = getattr(page, 'id', None)
            if not page_id:
                continue
            resource_ref = f'{cls.__name__},{page_id}'

            for command in value:
                if not command:
                    continue
                action = command[0]

                # Tryton One2Many commands may be expressed either as:
                # ('write', [ids], vals) / ('create', [vals]) / ('delete', [ids])
                # or the numeric form: (1, id, vals) / (0, 0, vals) / (2, id)
                if action == 'write' or action == 1:
                    if action == 1:
                        ids, vals = [command[1]], command[2]
                    else:
                        ids, vals = command[1], command[2]
                    if not ids or not vals:
                        continue
                    uris = URI.search([
                            ('id', 'in', ids),
                            ('resource', '=', resource_ref),
                            ])
                    if uris:
                        URI.write(uris, vals)
                elif action == 'delete' or action == 2:
                    ids = [command[1]] if action == 2 else command[1]
                    if not ids:
                        continue
                    uris = URI.search([
                            ('id', 'in', ids),
                            ('resource', '=', resource_ref),
                            ])
                    if uris:
                        URI.delete(uris)
                elif action == 'create' or action == 0:
                    records = [command[2]] if action == 0 else (command[1] or [])
                    if not records:
                        continue
                    to_create = []
                    for vals in records:
                        vals = dict(vals or {})
                        vals.setdefault('resource', resource_ref)
                        if 'site' not in vals:
                            site = getattr(page, 'site', None)
                            if getattr(site, 'id', None):
                                vals['site'] = site.id
                        to_create.append(vals)
                    if to_create:
                        URI.create(to_create)
                else:
                    # Ignore other One2Many operations; `uris` is computed.
                    continue

    @classmethod
    def _delete_generated_uris(cls, pages):
        if not pages:
            return
        pool = Pool()
        URI = pool.get('www.uri')
        resources = [f'{page.__name__},{page.id}' for page in pages if page.id]
        if resources:
            uris = URI.search([
                    ('resource', 'in', resources),
                    ])
            if uris:
                URI.delete(uris)

    @classmethod
    def _snapshot_uris(cls, page):
        pool = Pool()
        URI = pool.get('www.uri')
        if not getattr(page, 'id', None):
            return []
        resource_ref = f'{page.__name__},{page.id}'
        snapshot = []
        for uri in URI.search([
                    ('resource', '=', resource_ref),
                ], order=[('id', 'ASC')]):
            snapshot.append({
                    'id': uri.id,
                    'uri': uri.uri,
                    'site': uri.site.id if getattr(uri, 'site', None) else None,
                    'language': (
                        uri.language.id if getattr(uri, 'language', None)
                        else None),
                    'endpoint': (
                        uri.endpoint.id if getattr(uri, 'endpoint', None)
                        else None),
                    'show_sitemap': uri.show_sitemap,
                    'main_uri': (
                        uri.main_uri.id if getattr(uri, 'main_uri', None)
                        else None),
                    })
        return snapshot

    @classmethod
    def _restore_uris(cls, page, snapshot):
        if not snapshot:
            return
        pool = Pool()
        URI = pool.get('www.uri')
        cls._delete_generated_uris([page])
        resource_ref = f'{page.__name__},{page.id}'
        created_by_old_id = {}
        main_links = []
        for row in snapshot:
            values = {
                'resource': resource_ref,
                'uri': row['uri'],
                'site': row['site'],
                'language': row['language'],
                'endpoint': row['endpoint'],
                'show_sitemap': row['show_sitemap'],
            }
            created, = URI.create([values])
            created_by_old_id[row['id']] = created
            if row.get('main_uri'):
                main_links.append((created, row['main_uri']))
        if main_links:
            for created, old_main_id in main_links:
                main_uri = created_by_old_id.get(old_main_id)
                if main_uri:
                    URI.write([created], {'main_uri': main_uri.id})

    @classmethod
    def _find_published_pages_to_replace(cls, page):
        # finds the published copy that must be removed before publishing again
        pool = Pool()
        URI = pool.get('www.uri')
        if page.published_page:
            return [page.published_page]
        if not getattr(page, 'id', None):
            return []
        published_pages = cls.search([
                ('origin_page', '=', page.id),
                ('state', '=', 'published'),
                ])
        if published_pages:
            return published_pages
        target_uris = [
            uri['uri']
            for uri in cls._default_uris(page.name, page.site, state='published')
            if uri.get('uri')
            ]
        if not target_uris or not getattr(page, 'site', None):
            return []
        resource_ref = f'{cls.__name__},{page.id}'
        uris = URI.search([
                ('site', '=', page.site.id),
                ('resource', '!=', resource_ref),
                ('uri', 'in', target_uris),
                ])
        page_ids = set()
        for uri in uris:
            resource = getattr(uri, 'resource', None)
            if not resource:
                continue
            # The Reference is stored as "model,id".
            if isinstance(resource, str):
                if not resource.startswith(f'{cls.__name__},'):
                    continue
                try:
                    page_ids.add(int(resource.split(',', 1)[1]))
                except Exception:
                    continue
            else:
                try:
                    model_name, rec_id = resource
                except Exception:
                    continue
                if model_name == cls.__name__ and rec_id:
                    page_ids.add(rec_id)
        if not page_ids:
            return []
        return cls.search([
                ('id', 'in', list(page_ids)),
                ('state', '=', 'published'),
                ])

    @classmethod
    def _state_uri_prefix(cls, state):
        state = state or 'draft'
        if state == 'published':
            return ''
        return f'/{state}'

    @classmethod
    def _uri_from_name(cls, name, code, state='published'):
        if not name:
            return None
        base = slugify(name)
        if not base:
            return None
        prefix = cls._state_uri_prefix(state)
        return f'{prefix}/{code}/{base}'

    @classmethod
    def _sync_uri_state_prefix(cls, uri, state):
        if not uri:
            return uri
        draft_prefix = cls._state_uri_prefix('draft')
        if state == 'draft':
            if uri.startswith(draft_prefix):
                return uri
            return f'{draft_prefix}{uri}'
        if state == 'published' and uri.startswith(draft_prefix):
            synced = uri[len(draft_prefix):]
            return synced or '/'
        return uri

    @classmethod
    def _site_lang_codes(cls, site):
        pool = Pool()
        langs = []
        if getattr(site, 'languages', None):
            langs = [
                lang.code for lang in site.languages
                if getattr(lang, 'code', None)
            ]
        elif hasattr(site, 'id') and site.id:
            try:
                SiteLang = pool.get('www.site.lang')
                site_langs = SiteLang.search([('site', '=', site.id)])
                langs = [
                    sl.language.code for sl in site_langs
                    if getattr(sl, 'language', None)
                    and getattr(sl.language, 'code', None)
                ]
            except Exception:
                pass
        return langs

    @classmethod
    def _default_uris(cls, name, site=None, state='published'):
        langs = cls._site_lang_codes(site)
        pool = Pool()
        Lang = pool.get('ir.lang')
        languages = {
            lang.code: lang
            for lang in Lang.search([('code', 'in', langs)])
        }
        uris = []
        for code in langs:
            language = languages.get(code)
            if not language:
                continue
            uris.append({
                'language': language.id,
                'uri': cls._uri_from_name(name, code, state=state),
            })
        return uris

    @classmethod
    def delete(cls, pages):
        cls._delete_generated_uris(pages)
        super().delete(pages)

    @classmethod
    def write(cls, pages, values, *args):
        values = values.copy()
        super().write(pages, values, *args)
        if 'state' in values:
            cls.generate_uri(pages)
        elif 'name' in values or 'site' in values:
            cls.generate_uri(pages)

    @classmethod
    def validate(cls, pages):
        super().validate(pages)
        for page in pages:
            page.check_main_uri()

    def check_main_uri(self):
        pool = Pool()
        URI = pool.get('www.uri')
        if not getattr(self, 'id', None) or not getattr(self, 'site', None):
            return
        resource_ref = f'{self.__name__},{self.id}'
        main_uris = URI.search([
                ('site', '=', self.site.id),
                ('resource', '=', resource_ref),
                ('main_uri', '=', None),
                ])
        if self.main_uri_language and len(main_uris) > 1:
            raise UserError(
                gettext('voyager_cms.msg_page_main_uri_unique',
                  page=self.rec_name)
            )

    @classmethod
    @ModelView.button
    def generate_uri(cls, pages, sites=None):
        pool = Pool()
        URI = pool.get('www.uri')
        Model = pool.get('ir.model')

        endpoint_model = Model.search(
            [('name', '=', 'www.content.wrapper')],
            limit=1
        )
        if not endpoint_model:
            raise UserError(
                gettext('voyager_cms.msg_page_generate_uri_missing_endpoint')
            )

        endpoint = endpoint_model[0]

        site_ids = {site.id for site in sites} if sites is not None else None
        for page in pages:
            if site_ids is not None and page.site and page.site.id not in site_ids:
                continue
            if not page.site:
                raise UserError(
                    gettext('voyager_cms.msg_page_generate_uri_missing_site',
                      page=page.rec_name)
                )
            resource_ref = f'{page.__name__},{page.id}'
            existing_uris = {}
            existing_uris_by_language = {}
            for uri in URI.search([
                    ('resource', '=', resource_ref),
                    ('site', '=', page.site.id),
                ]):
                code = uri.language.code if uri.language else None
                existing_uris[(uri.uri, code)] = uri
                if code:
                    existing_uris_by_language[code] = uri
            selected_code = (
                page.main_uri_language.code
                if getattr(page, 'main_uri_language', None)
                and getattr(page.main_uri_language, 'code', None)
                else None
            )

            # Build desired rows, but preserve any manually edited URI value
            # for a given language when the record already exists. The purpose
            # of this button is to (re)sync records, not to override manual
            # slugs.
            desired_rows = cls._default_uris(
                page.name, page.site, state=page.state or 'draft')
            desired_uris = []
            Lang = pool.get('ir.lang')
            for row in desired_rows:
                uri_value = row.get('uri')
                language_id = row.get('language')
                if not language_id:
                    continue
                language = Lang(language_id)
                code = language.code if language else None
                existing = existing_uris_by_language.get(code) if code else None
                if existing and getattr(existing, 'uri', None):
                    uri_value = cls._sync_uri_state_prefix(
                        existing.uri, page.state or 'draft')
                # Ensure any existing URI missing endpoint gets fixed by the
                # regeneration.
                if uri_value:
                    desired_uris.append((uri_value, language_id))
            if not desired_uris:
                continue

            new_uris = []
            selected_uri = None

            for uri_value, language_id in desired_uris:
                language = Lang(language_id)
                code = language.code if language else None
                site_langs = cls._site_lang_codes(page.site)
                if code not in site_langs:
                    continue

                key = (uri_value, code)

                if key in existing_uris:
                    uri = existing_uris.pop(key)
                    existing_uris_by_language.pop(code, None)
                elif code in existing_uris_by_language:
                    uri = existing_uris_by_language.pop(code)
                    existing_uris.pop(
                        (uri.uri, uri.language.code if uri.language else None),
                        None)
                else:
                    uri = None

                if uri is None:
                    uri = URI.create([{
                                'resource': resource_ref,
                                'site': page.site.id,
                                'uri': uri_value,
                                'language': language.id,
                                'endpoint': endpoint.id,
                                }])[0]
                else:
                    URI.write([uri], {
                            'site': page.site.id,
                            'uri': uri_value,
                            'language': language.id,
                            'endpoint': endpoint.id,
                            })

                new_uris.append(uri)
                if selected_code and code == selected_code:
                    selected_uri = uri

            main_uri = selected_uri or (new_uris[0] if new_uris else None)
            if not main_uri:
                continue

            if (not getattr(page, 'main_uri_language', None)
                    or page.main_uri_language.id != main_uri.language.id):
                with without_check_access():
                    cls.write(
                        [page], {'main_uri_language': main_uri.language.id})

            # Ensure the chosen main URI satisfies the domain
            # (main_uri must be NULL). Clear first to avoid transient states
            # where another record points to the would-be main.
            URI.write(new_uris, {'main_uri': None})
            others = [uri for uri in new_uris if uri is not main_uri]
            if others:
                URI.write(others, {'main_uri': main_uri.id})

            conflicting_uris = []
            new_uri_ids = {uri.id for uri in new_uris if getattr(uri, 'id', None)}
            for uri in new_uris:
                duplicates = URI.search([
                        ('site', '=', page.site.id),
                        ('uri', '=', uri.uri),
                        ('id', 'not in', list(new_uri_ids) or [-1]),
                        ], limit=10)
                for duplicate in duplicates:
                    if duplicate.id not in {u.id for u in conflicting_uris}:
                        conflicting_uris.append(duplicate)
            if conflicting_uris:
                URI.delete(conflicting_uris)

            # Records already created/written above.
            if existing_uris:
                URI.delete(list(existing_uris.values()))

    @classmethod
    @ModelView.button
    @Workflow.transition('published')
    def publish(cls, pages):
        # turns the current draft into the new published page
        for page in pages:
            old_published_pages = cls._find_published_pages_to_replace(page)
            if old_published_pages:
                cls._delete_generated_uris(old_published_pages)
                cls.delete(old_published_pages)
            cls.write([page], {
                    'origin_page': None,
                    'published_page': None,
                    })

    @classmethod
    def _freeze_published_copy(cls, page):
        # keeps a frozen published copy while the current page goes back to draft
        if page.origin_page and page.origin_page.state == 'draft':
            return page
        old_published_pages = cls._find_published_pages_to_replace(page)
        if old_published_pages:
            cls._delete_generated_uris(old_published_pages)
            cls.delete(old_published_pages)
        published_page, = cls.copy([page], default={
                'state': 'published',
                'origin_page': page.id,
                'published_page': None,
                })
        cls.generate_uri([published_page])
        cls.write([page], {'published_page': published_page.id})
        return published_page

    @classmethod
    @ModelView.button
    @Workflow.transition('draft')
    def draft(cls, pages):
        # creates the frozen published copy and keeps editing on the same page
        for page in pages:
            uri_snapshot = cls._snapshot_uris(page)
            if page.state != 'draft':
                cls.write([page], {'state': 'draft'})
                try:
                    page.state = 'draft'
                except Exception:
                    pass
            published_page = cls._freeze_published_copy(page)
            cls._restore_uris(published_page, uri_snapshot)

    @classmethod
    def render_preview_content(cls, page):
        pool = Pool()
        Wrapper = pool.get('www.content.wrapper')
        site = page.site if page and page.site else None
        with Transaction().set_context(
                voyager_context=_build_preview_voyager_context(site),
                voyager_cms_preview=True):
            rendered = Wrapper(page=page).render()
        if hasattr(rendered, 'render'):
            content = rendered.render()
        else:
            content = str(rendered or '')
        if not (content or '').strip():
            return Element._build_preview_document(
                '<div style="padding: 1rem; color: #666; font-family: '
                'sans-serif;">'
                'No preview available.'
                '</div>',
                site=site)
        return Element._build_preview_document(content, site=site)

    @fields.depends('site', 'name', 'element')
    def get_preview(self, name=None):
        if not self.site:
            return Element._build_preview_document(
                '<div style="padding: 1rem; color: #666; font-family: '
                'sans-serif;">'
                'Select a site to preview the page.'
                '</div>',
                site=None).encode()
        try:
            return self.render_preview_content(self).encode()
        except Exception as exc:
            return Element._build_preview_document(
                '<div style="padding: 1rem; font-family: monospace; '
                'white-space: pre-wrap; color: #b91c1c;">'
                f'{escape(str(exc) or "Preview not available.")}'
                '</div>'
            ).encode()

    @fields.depends('id')
    def get_preview_filename(self, name=None):
        return f'page-preview-{self.id or "new"}.html'


class Element(sequence_ordered(), ModelSQL, ModelView):
    __name__ = 'www.element'

    name = fields.Char('Name', required=True,
        states=CHILD_PAGE_STATES, depends=CHILD_PAGE_DEPENDS)
    valid_models = fields.Function(
        fields.Many2Many('ir.model', None, None, 'Valid Models'),
        'get_valid_models')
    model = fields.Many2One('ir.model', 'Model', required=True,
        domain=[
            ('id', 'in', Eval('valid_models', [])),
        ],
        states=CHILD_PAGE_STATES, depends=CHILD_PAGE_DEPENDS + ['valid_models'])
    page = fields.Many2One('www.page', 'Page', ondelete='CASCADE',
        states=CHILD_PAGE_STATES, depends=CHILD_PAGE_DEPENDS)
    page_state = fields.Function(fields.Char('Page State'),
        'on_change_with_page_state')
    schema = fields.One2Many('www.schema', 'element', "Schema",
        size=1, add_remove=[('element', '=', None)],
        states=SCHEMA_STATES, depends=SCHEMA_DEPENDS)
    show_preview_fields = fields.Boolean(
        'Show Preview Fields',
        states=CHILD_PAGE_STATES, depends=CHILD_PAGE_DEPENDS)
    preview = fields.Function(
        fields.Binary('HTML Preview', filename='preview_filename'),
        'get_preview')
    preview_filename = fields.Function(
        fields.Char('Preview Filename', readonly=True),
        'get_preview_filename')

    @staticmethod
    def default_show_preview_fields():
        return True

    @classmethod
    def view_attributes(cls):
        return super().view_attributes() + [
            ('/form/notebook/page[@id="preview"]', 'states', {
                    'invisible': ~Bool(Eval('show_preview_fields', True)),
                    }),
            ]

    @classmethod
    def default_valid_models(cls):
        return cls._element_model_ids()

    @staticmethod
    def _element_model_ids():
        pool = Pool()
        Model = pool.get('ir.model')
        model_names = sorted({
            name for name, klass in pool.iterobject()
            if issubclass(klass, ComponentCMS)
        })
        if not model_names:
            return []
        return [model.id for model in Model.search([
                    ('name', 'in', model_names),
                    ])]

    @classmethod
    def get_valid_models(cls, elements, name):
        model_ids = cls._element_model_ids()
        return {
            element.id: model_ids
            for element in elements
        }

    @fields.depends('page', '_parent_page.state')
    def on_change_with_page_state(self, name=None):
        if self.page:
            return self.page.state
        return None

    @classmethod
    def delete(cls, elements):
        pool = Pool()
        Schema = pool.get('www.schema')
        schemas = [
            schema for element in elements
            for schema in (getattr(element, 'schema', None) or [])
        ]
        if schemas:
            Schema.delete(schemas)
        super().delete(elements)

    @classmethod
    def _preview_image(cls):
        return (
            'data:image/svg+xml,'
            '%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 '
            'viewBox=%220 0 1200 800%22%3E'
            '%3Crect width=%221200%22 height=%22800%22 fill=%22%23e2e8f0%22/%3E'
            '%3Ctext x=%22600%22 y=%22400%22 text-anchor=%22middle%22 '
            'font-family=%22sans-serif%22 font-size=%2264%22 '
            'fill=%22%23475569%22%3EPreview%3C/text%3E%3C/svg%3E'
        )

    @classmethod
    def _preview_selection_value(cls, field_name, field):
        options = getattr(field, 'selection', None) or []
        if isinstance(options, str):
            selection_getter = getattr(cls, options, None)
            if callable(selection_getter):
                try:
                    options = selection_getter()
                except TypeError:
                    options = []
        values = []
        for option in options or []:
            value = option[0] if isinstance(option, (list, tuple)) else option
            if value not in (None, ''):
                values.append(value)
        return values[0] if values else ''

    @classmethod
    def _preview_value_for_field(cls, field_name, field):
        field_name = field_name.lower()
        integer_types = tuple(t for t in [
            getattr(fields, 'Integer', None),
            getattr(fields, 'BigInteger', None),
        ] if t)
        numeric_types = tuple(t for t in [
            getattr(fields, 'Float', None),
            getattr(fields, 'Numeric', None),
        ] if t)

        if isinstance(field, fields.Many2One):
            return None
        if isinstance(field, fields.One2Many):
            return []
        if isinstance(field, fields.Selection):
            return cls._preview_selection_value(field_name, field)
        if isinstance(field, fields.Date):
            return date.today()
        if isinstance(field, fields.Boolean):
            return True
        if integer_types and isinstance(field, integer_types):
            return 3
        if numeric_types and isinstance(field, numeric_types):
            return 3
        if isinstance(field, fields.Binary):
            return cls._preview_image().encode('utf-8')
        if isinstance(field, fields.Char):
            return 'Preview'
        if isinstance(field, fields.Text):
            return (
                'Preview content. This placeholder is shown until a schema '
                'with real content is assigned.'
            )
        return None

    @classmethod
    def _build_preview_schema(cls, include_visual=True):
        pool = Pool()
        Schema = pool.get('www.schema')

        schema = Schema()
        for field_name, field in Schema._fields.items():
            if field_name in {
                    'element', 'id', 'create_uid', 'create_date',
                    'write_uid', 'write_date', 'rec_name', 'model_name'}:
                continue
            value = cls._preview_value_for_field(field_name, field)
            if value is not None or isinstance(field, fields.Many2One):
                setattr(schema, field_name, value)
        return schema

    @classmethod
    def _build_preview_schema_with_values(cls, schema):
        preview_schema = cls._build_preview_schema(include_visual=bool(schema))
        if not schema:
            return preview_schema

        for field_name in getattr(preview_schema, '_fields', {}):
            field = preview_schema._fields[field_name]
            if isinstance(field, fields.One2Many):
                continue
            if field_name in {'id', 'create_uid', 'create_date',
                    'write_uid', 'write_date', 'rec_name', 'model_name'}:
                continue
            if not hasattr(schema, field_name):
                continue
            value = getattr(schema, field_name)
            if value is None:
                continue
            if isinstance(value, str) and value == '':
                continue
            if isinstance(value, (list, tuple)) and not value:
                continue
            setattr(preview_schema, field_name, value)
        return preview_schema

    @classmethod
    def _preview_enabled(cls, element):
        context = getattr(Transaction(), 'context', {}) or {}
        if not context.get('voyager_cms_preview'):
            return True
        return bool(getattr(element, 'show_preview_fields', True))

    @classmethod
    def get_element_schema(cls, model, schema=None, show_preview_fields=True):
        provided_schema = schema is not None
        if isinstance(schema, (list, tuple)):
            schema = next(
                (item for item in schema if getattr(item, 'id', None)),
                schema[0] if schema else None)
        if (
                Transaction().context.get('voyager_cms_preview')
                and 'schema' in getattr(model, '_fields', {})):
            return cls._build_preview_schema_with_values(schema)
        if provided_schema:
            return schema
        if schema:
            return schema
        return None

    @classmethod
    def get_element_kwargs(cls, model, schema=None, show_preview_fields=True):
        schema = cls.get_element_schema(
            model, schema, show_preview_fields=show_preview_fields)
        if not schema:
            return {}

        kwargs = {}
        if 'schema' in model._fields:
            kwargs['schema'] = schema
        return kwargs

    @classmethod
    def _build_preview_document(
            cls, content, extra_head='', site=None, model_name=None):
        base_url = http_host()
        base_styles = ''
        # Inject Tailwind only for standalone element previews.
        if not site:
            base_styles = (
                '<link rel="stylesheet" '
                'href="https://cdn.jsdelivr.net/npm/tailwindcss@2.2.19/dist/tailwind.min.css"/>'
            )
        return (
            '<!DOCTYPE html>'
            '<html lang="ca">'
            '<head>'
            '<meta charset="utf-8"/>'
            '<meta name="viewport" content="width=device-width, initial-scale=1"/>'
            f'<base href="{base_url}"/>'
            f'{extra_head}'
            f'{base_styles}'
            '</head>'
            '<body>'
            f'{content}'
            '</body>'
            '</html>'
        )

    @classmethod
    def render_with_site_layout(
            cls, site, content, title, preview_chrome=False):
        if not site:
            return content

        context = getattr(Transaction(), 'context', {}) or {}
        preview = bool(context.get('voyager_cms_preview'))
        pool = Pool()
        layout_element = site.layout
        layout = None
        if layout_element and layout_element.model:
            LayoutModel = pool.get(layout_element.model.name)
            layout = LayoutModel(
                **cls.get_element_kwargs(
                    LayoutModel, layout_element.schema))
        with Transaction().set_context(
                voyager_context=(
                    _build_preview_voyager_context(site)
                    if preview else _get_voyager_context(site)),
                voyager_cms_preview=preview):
            if preview and site and not preview_chrome:
                with div() as wrapped:
                    header_element = site.header
                    if header_element and header_element.model:
                        try:
                            HeaderModel = pool.get(header_element.model.name)
                            HeaderModel(**Element.get_element_kwargs(
                                HeaderModel, header_element.schema)).tag()
                        except Exception:
                            pass

                    if content:
                        if hasattr(content, 'render'):
                            wrapped.add(content)
                        else:
                            raw(str(content))

                    footer_element = site.footer
                    if footer_element and footer_element.model:
                        try:
                            FooterModel = pool.get(footer_element.model.name)
                            FooterModel(**Element.get_element_kwargs(
                                FooterModel, footer_element.schema)).tag()
                        except Exception:
                            try:
                                pool.get('www.footer')().tag()
                            except Exception:
                                pass
                    else:
                        try:
                            pool.get('www.footer')().tag()
                        except Exception:
                            pass
                content = wrapped
            if layout is None:
                return content
            rendered = _render_layout_instance(layout, content, title)
        return rendered

    @classmethod
    def render_element_content(
            cls, model_name, schema=None, show_preview_fields=True):
        pool = Pool()
        ElementModel = pool.get(model_name)
        with div() as content:
            tag = ElementModel(
                **cls.get_element_kwargs(
                    ElementModel, schema)
            ).tag()
            if tag is not None and not getattr(content, 'children', None):
                content.add(tag)
        return content

    @classmethod
    def render_preview_content(cls, element):
        site = element.page.site if element.page and element.page.site else None
        with Transaction().set_context(
                voyager_context=_build_preview_voyager_context(site),
                voyager_cms_preview=True):
            rendered = cls.render_element_content(
                element.model.name,
                element.schema)
            if site:
                # element sense header footer
                rendered = cls.render_with_site_layout(
                    site, rendered, element.page.name or element.name,
                    preview_chrome=True)
        if hasattr(rendered, 'render'):
            content = rendered.render()
        else:
            content = str(rendered or '')
        if not (content or '').strip():
            return cls._build_preview_document(
                '<div style="padding: 1rem; color: #cbd5e1; '
                'font-family: sans-serif;">'
                'No preview available.'
                '</div>',
                site=site,
                model_name=element.model.name)
        return cls._build_preview_document(
            content, site=site, model_name=element.model.name)

    @fields.depends('model', 'schema', 'show_preview_fields', 'page')
    def get_preview(self, name=None):
        if not self.page:
            return b''
        try:
            content = self.render_preview_content(self)
        except Exception as exc:
            content = (
                '<div style="padding: 1rem; font-family: monospace; '
                'white-space: pre-wrap; color: #fca5a5;">'
                f'{escape(str(exc) or "Preview not available.")}'
                '</div>'
            )
            content = self._build_preview_document(
                content,
                site=self.page.site if self.page and self.page.site else None,
                model_name=self.model.name)
        return content.encode()

    @fields.depends('id')
    def get_preview_filename(self, name=None):
        return f'element-preview-{self.id or "new"}.html'


class Schema(ModelSQL, ModelView):
    __name__ = 'www.schema'

    element = fields.Many2One('www.element', 'Element',
        ondelete='CASCADE')
    model_name = fields.Function(fields.Char('Model Name'),
        'on_change_with_model_name')
    page_state = fields.Function(fields.Char('Page State'),
        'on_change_with_page_state')
    visible_fields = fields.Function(
        fields.MultiSelection('get_schema_fields', 'Visible Fields'),
        'on_change_with_visible_fields')

    @classmethod
    def _schema_content_fields(cls):
        return [
            name for name, field in cls._fields.items()
            if 'visible_fields' in (getattr(field, 'depends', []) or [])
            ]

    @classmethod
    def get_schema_fields(cls):
        return [(name, cls._fields[name].string or name)
            for name in cls._schema_content_fields()]

    @classmethod
    def _schema_fields_for_model(cls, model_name):
        content_fields = cls._schema_content_fields()
        if not model_name:
            return content_fields

        try:
            model = Pool().get(model_name)
        except Exception:
            return content_fields
        fields_ = getattr(model, '__fields__', None)
        if callable(fields_):
            fields_ = fields_()
        if isinstance(fields_, str):
            fields_ = [fields_]
        fields_ = [name for name in (fields_ or []) if name in content_fields]
        if 'background' in content_fields and 'background' not in fields_:
            fields_.append('background')
        if fields_:
            return fields_
        return content_fields

    @fields.depends('element', '_parent_element.model')
    def on_change_with_model_name(self, name=None):
        if self.element and self.element.model:
            return self.element.model.name
        return None

    @fields.depends('element', '_parent_element.page_state')
    def on_change_with_page_state(self, name=None):
        if self.element:
            return self.element.page_state
        return None

    @fields.depends('element', '_parent_element.model')
    def on_change_with_visible_fields(self, name=None):
        model_name = None
        if self.element and self.element.model:
            model_name = self.element.model.name
        return self._schema_fields_for_model(model_name)

    def get_rec_name(self, name):
        if self.element:
            return self.element.rec_name
        return super().get_rec_name(name)

    @classmethod
    def search_rec_name(cls, name, clause):
        return [('element.rec_name', *clause[1:])]


class ContentWrapper(Endpoint):
    __name__ = 'www.content.wrapper'
    _url = '/content-wrapper'
    _type = []
    page = fields.Many2One('www.page', 'Page')

    def get_not_found_content(self):
        with div() as content:
            content.add(div(_("Page not found")))
        return content

    def get_not_found_title(self):
        return _("Page not found")

    def render(self):
        pool = Pool()
        Element = pool.get('www.element')
        layout_element = self.site.layout if self.site else None
        layout = None
        if layout_element and layout_element.model:
            LayoutModel = pool.get(layout_element.model.name)
            layout = LayoutModel(
                **Element.get_element_kwargs(
                    LayoutModel, layout_element.schema))

        def _render_layout(content, title):
            if self.site:
                with div() as wrapped:
                    header_element = self.site.header
                    if header_element and header_element.model:
                        try:
                            HeaderModel = pool.get(header_element.model.name)
                            HeaderModel(**Element.get_element_kwargs(
                                HeaderModel, header_element.schema)).tag()
                        except Exception:
                            pass

                    if content:
                        if hasattr(content, 'render'):
                            wrapped.add(content)
                        else:
                            raw(str(content))

                    footer_element = self.site.footer
                    if footer_element and footer_element.model:
                        try:
                            FooterModel = pool.get(footer_element.model.name)
                            FooterModel(**Element.get_element_kwargs(
                                FooterModel, footer_element.schema)).tag()
                        except Exception:
                            try:
                                pool.get('www.footer')().tag()
                            except Exception:
                                pass
                    else:
                        try:
                            pool.get('www.footer')().tag()
                        except Exception:
                            pass
                content = wrapped
            return _render_layout_instance(layout, content, title)

        if not self.page:
            return _render_layout(
                content=self.get_not_found_content(),
                title=self.get_not_found_title(),
            )

        with div() as page_content:
            for element in self.page.element:
                ElementModel = pool.get(element.model.name)
                ElementModel(
                    **Element.get_element_kwargs(
                        ElementModel, element.schema)
                ).tag()

        return _render_layout(content=page_content, title=self.page.name)


class FileWrapper(Endpoint):
    __name__ = 'www.file.wrapper'
    _url = '/file-wrapper'
    _type = []
    file = fields.Many2One('www.file', 'File')

    def render(self):
        if not self.file or not self.file.file:
            return Response('File not found', status=404,
                content_type='text/plain')
        mime_type = magic.from_buffer(bytes(self.file.file), mime=True)
        response = Response(
            self.file.file,
            content_type=mime_type or 'application/octet-stream')
        if getattr(self.file, 'download', False):
            if getattr(self.file, 'filename', None):
                response.headers['Content-Disposition'] = (
                    f'attachment; filename="{self.file.filename}"')
            else:
                response.headers['Content-Disposition'] = 'attachment'
        return response


class ArticleWrapper(Endpoint):
    __name__ = 'www.article.wrapper'
    _url = '/article-wrapper'
    _type = []

    def render(self):
        raise NotImplementedError


class VoyagerURI(metaclass=PoolMeta):
    __name__ = 'www.uri'

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls.show_sitemap.help = lazy_gettext('voyager_cms.msg_help_uri_show_sitemap')

    @classmethod
    def _sitemap_where(cls, table, site):
        pool = Pool()
        Article = pool.get('www.article')
        Page = pool.get('www.page')

        article = Article.__table__()
        page = Page.__table__()

        where = super()._sitemap_where(table, site)
        draft_articles = article.select(
            Concat(Article.__name__ + ',', Cast(article.id, 'TEXT')),
            where=article.state == 'draft')
        draft_pages = page.select(
            Concat(Page.__name__ + ',', Cast(page.id, 'TEXT')),
            where=page.state == 'draft')

        return where & (
            (table.resource == None)
            | ~table.resource.in_(draft_articles)
            | ~table.resource.in_(draft_pages)
        )

    @classmethod
    def _get_resources(cls):
        return super()._get_resources() + [
            'www.page', 'www.file', 'www.article']


class VoyagerMenu(metaclass=PoolMeta):
    __name__ = 'www.menu'

    element = fields.Many2One('www.element', 'Element',
        states={
            'invisible': Eval('type') != 'element',
        },
        depends=['type'],
        ondelete='SET NULL')

    @classmethod
    def __setup__(cls):
        super().__setup__()
        if ('element', 'Element') not in cls.type.selection:
            cls.type.selection.append(('element', 'Element'))


class SiteLang(ModelSQL):
    __name__ = 'www.site.lang'

    site = fields.Many2One('www.site', 'Site', required=True,
        ondelete='CASCADE')
    language = fields.Many2One('ir.lang', 'Language', required=True)


class VoyagerSite(metaclass=PoolMeta):
    __name__ = 'www.site'

    header = fields.Many2One('www.element', 'Header', ondelete='SET NULL')
    footer = fields.Many2One('www.element', 'Footer', ondelete='SET NULL')
    layout = fields.Many2One('www.element', 'Layout', ondelete='SET NULL')
    main_language = fields.Many2One('ir.lang', 'Main Language')
    languages = fields.Many2Many(
        'www.site.lang', 'site', 'language', 'Languages')
    seo_title_prefix = fields.Char('SEO Title Prefix')
    seo_title_suffix = fields.Char('SEO Title Suffix')
    seo_title_separator = fields.Char('SEO Title Separator')

    @staticmethod
    def _allow_page_state_in_environment(page, web_prefix=None):
        if not page:
            return True
        # Requests coming from Tryton routes always pass a web_prefix and must
        # keep draft pages reachable for internal use and development.
        if web_prefix:
            return True
        # Standalone voyager/app.py requests do not pass a web_prefix and must
        # expose only published pages.
        return page.state == 'published'

    def check_request_uri(self, voyager_uri, web_prefix=None):
        if not super().check_request_uri(voyager_uri, web_prefix):
            return False

        resource = voyager_uri.resource
        resource_model = getattr(resource, '__name__', None)
        if resource_model == 'www.article':
            return resource.active
        if resource_model == 'www.page':
            return self._allow_page_state_in_environment(
                resource, web_prefix)
        return True

    @classmethod
    def delete(cls, sites):
        pool = Pool()
        Page = pool.get('www.page')
        URI = pool.get('www.uri')
        site_ids = [site.id for site in sites if getattr(site, 'id', None)]

        if site_ids:
            pages = Page.search([
                    ('site', 'in', site_ids),
                    ])
            if pages:
                Page.delete(pages)

            uris = URI.search([
                    ('site', 'in', site_ids),
                    ])
            if uris:
                URI.delete(uris)

        super().delete(sites)


class ComponentCMS(Component):
    __fields__ = []

    @staticmethod
    def _render_child_element(name=None, schema=None, element=None):
        pool = Pool()
        if element is not None:
            name = element.model.name if element and element.model else None
            schema = element.schema if element else schema
        if not name:
            return None

        try:
            ElementModel = pool.get(name)
            if schema:
                return ElementModel(schema=schema[0]).tag()
            return ElementModel().tag()
        except Exception:
            return None
