"""The online shop the reference products are sold in (Shopify).

* :mod:`.model`: what the scraper writes to the shop and the port the shop is reached through
  (:class:`~.model.ShopGateway`), independent of the platform;
* :mod:`.listing`: a scraped product turned into a :class:`~.model.Listing` (pure);
* :mod:`.config`: ``options.shop_export`` of the reference competitor;
* :mod:`.shopify` and :mod:`.shopify_client`: the Shopify adapter (Admin GraphQL API).

The worker tasks that use them live in :mod:`competitor_catalog.services` (``shop_export``,
``shop_price_update``, ``shop_stock_update``).
"""
