// Run in a logged-in checkout page against the live store fixtures in retail.py.
async (payload) => {
    const find = selector => document.querySelector(selector);
    const waitFor = async (condition, description) => {
        const deadline = performance.now() + 5000;
        while (!condition()) {
            if (performance.now() > deadline) throw new Error(description);
            await new Promise(requestAnimationFrame);
        }
    };
    const shown = selector => {
        let ready = false;
        find(selector).addEventListener('shown.bs.modal', () => { ready = true; }, { once: true });
        return () => ready;
    };
    const assertText = (selector, expected) => {
        const element = find(selector);
        if (!element || element.textContent !== expected || element.childElementCount) {
            throw new Error('Expected literal text in ' + selector);
        }
    };
    const assertSafe = () => {
        if (window.__xss !== undefined || find('img[onerror]')) throw new Error('Unsafe checkout rendering');
    };

    const productShown = shown('#product-selection-modal');
    window.searchProductByName('可乐330ml');
    await waitFor(() => find('#product-selection-modal.show .select-product-btn'), 'No product results');
    assertText('#product-selection-content .card-title', payload);
    assertSafe();
    await waitFor(productShown, 'product modal did not open');
    find('.select-product-btn').click();
    await waitFor(() => !document.body.classList.contains('modal-open'), 'Product modal did not close');
    assertText('#product-table-body td:first-child', payload);
    assertText('#product-table-body td:nth-child(4)', payload);
    assertText('.swal2-title', '已添加商品: ' + payload);
    assertSafe();

    const memberShown = shown('#member-selection-modal');
    window.searchMember('可乐');
    await waitFor(() => find('#member-selection-modal.show .select-member-btn'), 'No member results');
    const card = [...document.querySelectorAll('#member-selection-content .card')]
        .find(item => item.querySelector('.card-title').textContent === payload);
    if (!card || card.querySelector('.card-text').textContent !== '电话: ' + payload) {
        throw new Error('Member name or phone was not literal text');
    }
    assertSafe();
    await waitFor(memberShown, 'member modal did not open');
    card.querySelector('button').click();
    await waitFor(() => !document.body.classList.contains('modal-open'), 'Member modal did not close');
    assertText('#member-name-value', payload);
    assertText('#member-phone-value', payload);

    const memberId = find('#member-id').value;
    window.selectMember('1/..', 'invalid', 1, 'invalid');
    window.addProductToList({ id: '1"] [data', name: payload });
    if (!memberId || find('#member-id').value !== memberId || find('#product-table-body').rows.length !== 1) {
        throw new Error('Accepted an invalid identifier');
    }
    window.showAlert('error', payload);
    await new Promise(requestAnimationFrame);
    assertText('.swal2-title', payload);
    assertSafe();
    return true;
}
