// Both checkout and draft sales display untrusted catalog and member data.
function saleSelectionCard(title, details, buttonClass, label, onSelect) {
    const card = document.createElement('div');
    card.className = 'card mb-2';
    const body = document.createElement('div');
    body.className = 'card-body';
    const heading = document.createElement('h5');
    heading.className = 'card-title';
    heading.textContent = title;
    const text = document.createElement('p');
    text.className = 'card-text';
    text.textContent = details;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-primary ' + buttonClass;
    button.textContent = label;
    button.addEventListener('click', onSelect);
    body.append(heading, text, button);
    card.append(body);
    return card;
}
